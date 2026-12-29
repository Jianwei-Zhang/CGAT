"""Shared, disk-backed telomere targets; no target extension or global clustering.

The exact sampled-seed index is an admissibility filter, not an approximate
nearest-neighbour/top-N search. Every locally unique, complex query 21-mer is
used to preserve legacy retrieval. Native batches keep full context unless a
terminal-window certificate proves a crop cannot change the decision.
"""
from TelomereEvidence import terminal_array, chained_tail, landmarks, relaxed_witness, locus_probes, unique_on_chromosome, chain_probes
import TelomereEvidence
import csv
import json
import fcntl
import hashlib
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from ResourceLeaseClient import BrokerClient, request
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import numpy as np
from functools import lru_cache
from itertools import groupby

from Bio import SeqIO
from ExtensionFamilies import atomic_json, fingerprint, read_json
from FamilyTools import content_hash, fast_file_fingerprint
from FamilyOverlap import MummerOverlap

TEL_ALIGNER_ENV = "DEGAP_TEL_ALIGNER"
_READ_TYPE_PRESETS = {
    "hifi": "map-hifi",
    "ont": "map-ont",
    "mixed": "map-ont",
    "contig": "asm5",
    "asm": "asm5",
    "assembly": "asm5",
    "seed": "asm5",
}

POLICY = {"version": "telomere-targets-v2-certified-window", "k": 21, "stride": 20,
          "anchor_span": 500, "anchor_seeds": 3, "min_support": 2,
          "support_bases": 200, "support_identity": 80.0, "projection_limit": 1000,
          "batch_records":256, "batch_bases":8*1024*1024, "anchor_grid":50,
          "ranking": "identity-overlap-overhang-readid-sequence-v1"}
_TRANS = str.maketrans("ACGT", "0123")


@lru_cache(maxsize=65536)
def seed_code(word):
    if len(word) != POLICY["k"] or any(c not in "ACGT" for c in word):
        return None
    # A telomeric motif (including rotations), homopolymer or short tandem
    # repeat is not a chromosome-assignment anchor. No pool-frequency filter:
    # a genuine high-depth locus must not be discarded because many reads share it.
    if max(word.count(c) for c in "ACGT") > len(word) * .8:
        return None
    if any(word[p:] == word[:-p] for p in range(1, 13)):
        return None
    if len({word[i:i+3] for i in range(len(word)-2)}) < 10:
        return None
    return int(word.translate(_TRANS), 4)


def query_seeds(sequence):
    """Keep only keys unique within this cumulative chromosome sequence."""
    keys, repeated = {}, set()
    k = POLICY["k"]
    for pos in range(len(sequence)-k+1):
        code = seed_code(sequence[pos:pos+k])
        if code is None or code in repeated:
            continue
        if code in keys:
            del keys[code]
            repeated.add(code)
        else:
            keys[code] = pos
    return keys


def terminal_window(n, length, end, edge, identity):
    # IDY is printed to two decimals. Above 50.01%, the alignment columns
    # (hence ref span) cannot exceed twice the read length: every match uses
    # a query base. At permissive thresholds use the entire reference.
    width = min(n, edge + 2*length + 2000) if identity >= 50.01 else n
    return (0, width) if end == 'L' else (n-width, n)


_BASES = bytes('ACGT'.find(chr(i)) % 4 for i in range(256))


_RC = str.maketrans('ACGT', 'TGCA')


@lru_cache(maxsize=8)
def _known_extension_limit(executable, digest):
    version = subprocess.run([executable, '--version'], capture_output=True, text=True)
    return 10000 if version.returncode == 0 and (version.stdout+version.stderr).strip() == '4.0.1' else None


class CropCertificate:
    """Sufficient (not necessary) proof that a MUMmer 4.0.1 crop is inert.

    postnuc.cc caps extension at MAX_ALIGNMENT_LENGTH=10000; cluster target
    selection also takes min(distance to reference end, distance to query end).
    Keep both guards. Fail closed for other tools, ambiguous input or large
    auxiliary maps. Do NOT use complexity-filtered or unique words here.
    """
    def __init__(self, ref, end, limit):
        self.end, self.limit = end, limit
        self.extreme = None
        if limit and len(ref) <= 2000000 and not set(ref).difference('ACGT'):
            # The occurrence closest to the discarded flank suffices.
            order = range(len(ref)-20)
            if end == 'R': order = reversed(order)
            self.extreme = {ref[i:i+21]:i for i in order}

    def permits(self, batch, lo, hi):
        if self.extreme is None:
            return False
        for row, seq in batch:  # all legacy competitors, on BOTH orientations
            if set(seq).difference('ACGT'):
                return False
            guard = max(self.limit, len(seq)) + 40
            for strand in (seq, seq.translate(_RC)[::-1]):
                for i in range(0, len(seq)-20, 20):
                    pos = self.extreme.get(strand[i:i+21])
                    if pos is not None and (pos >= hi-guard if self.end=='L' else pos <= lo+guard):
                        return False
        # Every exact seed of length >=40 contains a read-stride-20 word of
        # length 21. Thus no seed or competing occurrence can touch the cut,
        # and native extension cannot even inspect the artificial boundary.
        return True


def lift_delta(source, dest, full_fasta, pool, offset, width, length):
    """Restore original coordinates *before* the global delta-filter -m LIS."""
    with source.open() as inp, dest.open('w') as out:
        inp.readline()
        if inp.readline().strip() != 'NUCMER': raise ValueError('Invalid window delta header')
        out.write(f'{full_fasta} {pool}\nNUCMER\n')
        for line in inp:
            fields = line.split()
            if line.startswith('>'):
                if len(fields)!=4 or fields[0]!='>chromosome' or int(fields[2])!=width:
                    raise ValueError('Invalid window delta sequence dimensions')
                fields[2] = str(length)
            elif len(fields)==7:
                for i in (0,1):
                    pos = int(fields[i])
                    if not 1<=pos<=width: raise ValueError('Out-of-window delta block')
                    fields[i] = str(offset+pos)
            else:
                out.write(line); continue
            out.write(' '.join(fields)+'\n')


class ReachableGrid:
    """Necessary, not sufficient: unique full-reference anchor words on the
    same reference grid used by _eligible, at *any* read offset. An 8-mer
    lookup shortlists offsets in C; full word equality decides membership.
    """
    def __init__(self, reference, keys, window):
        lo, hi = window
        self.positions = {reference[pos:pos+POLICY['k']]:pos for pos in keys.values()
                          if lo <= pos < hi and pos % POLICY['anchor_grid'] == 0}
        self.prefix = np.zeros(65536, dtype=bool)
        for word in self.positions:
            self.prefix[int(word[:8].translate(_TRANS), 4)] = True

    def matches(self, seq, lo, hi):
        k = POLICY['k']
        if not self.positions or len(seq) < k:
            return
        a = np.frombuffer(seq.encode('ascii').translate(_BASES), dtype=np.uint8).astype(np.uint16)
        for j in (1, 2, 4):
            a = (a[:-j] << (2*j)) | a[j:]
        for i in np.flatnonzero(self.prefix[a[:len(seq)-k+1]]):
            pos = self.positions.get(seq[i:i+k])
            if pos is not None and lo <= pos < hi:
                yield pos, int(i)

    def possible(self, seq, lo, hi):
        hits = set()
        for pos, _ in self.matches(seq, lo, hi):
            hits.add(pos)
            if len(hits) >= POLICY['anchor_seeds'] and max(hits)-min(hits)+POLICY['k'] >= POLICY['anchor_span']:
                return True
        return False

    def compatible_diagonal(self, seq, window, n, end, edge, min_length):
        # All _eligible grid anchors in ONE block share d=(s2-1)-(s1-1).
        # Overestimate its permissible interval for each occurrence; never
        # assume uniform indels, monotonic read offsets, or seed-index phase.
        lo, hi = window
        low, high = ((-edge, len(seq)-min_length) if end == 'L' else
                     (-(n-min_length), edge-lo))
        events = []
        for pos, q in self.matches(seq, lo, hi):
            tolerance = max(edge, (pos-lo+4)//5)
            a, b = max(low, q-pos-tolerance), min(high, q-pos+tolerance)
            if a <= b:
                events.extend(((a, pos, 1), (b+1, pos, -1)))
                if len(events) > 8192:
                    return True  # inconclusive is never a rejection
        active = Counter()
        # Group ties: a closed integer interval ends immediately before b+1.
        for _, group in groupby(sorted(events), key=lambda row: row[0]):
            for _, pos, change in group:
                active[pos] += change
                if not active[pos]: del active[pos]
            if len(active) >= POLICY['anchor_seeds'] and max(active)-min(active)+POLICY['k'] >= POLICY['anchor_span']:
                return True
        return False


def prefix_projection(reference, query, *, unique=True):
    """Global reference / free query suffix edit alignment, for <= edge bases.

    Return the unique best query cut. Ambiguous cuts never authorize a splice.
    The chromosome sequence itself is retained; this only locates a read cut.
    """
    if not reference:
        return 0
    if len(reference) > 1000:
        raise ValueError("Terminal projection exceeds the bounded 1000 bp window")
    allowance = max(1, math.floor(len(reference)*.2))
    query = query[:len(reference)+allowance]
    previous = list(range(len(query)+1))
    for i, a in enumerate(reference, 1):
        current = [i]
        for j, b in enumerate(query, 1):
            current.append(min(previous[j]+1, current[j-1]+1, previous[j-1]+(a != b)))
        previous = current
    best = min(previous)
    cuts = [j for j, score in enumerate(previous) if score == best]
    if best > allowance or (unique and len(cuts) != 1):
        return None
    return cuts[0]


class TargetIndex:
    """One immutable SQLite postings index per pool content, shared across ends."""
    def __init__(self, pool, shared_directory):
        self.pool = Path(pool).resolve()
        self.source_hash = content_hash(self.pool)
        self.identity = fingerprint({"schema": "telomere-target-index-v2",
                                     "source": self.source_hash,
                                     "k": POLICY["k"], "stride": POLICY["stride"],
                                     "seed_policy": POLICY["version"], "code_sha256": content_hash(__file__)})
        shared = Path(shared_directory).resolve()
        shared.mkdir(parents=True, exist_ok=True)
        self.directory = shared / self.identity
        with (shared / (self.identity + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not (self.directory / "index.json").exists():
                self._build(shared)
            self.manifest = read_json(self.directory / "index.json")
            body = {k: v for k, v in self.manifest.items() if k != "payload_sha256"}
            if (self.manifest.get("payload_sha256") != fingerprint(body) or
                    self.manifest.get("identity") != self.identity):
                raise ValueError("Changed completed telomere index manifest")
            for name, digest in self.manifest["files"].items():
                if content_hash(self.directory / name) != digest:
                    raise ValueError(f"Changed completed telomere index: {name}")
        self.db = sqlite3.connect((self.directory / "targets.sqlite").as_uri()+"?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        self.fasta = (self.directory / "targets.fa").open("rb")

    def close(self):
        self.db.close()
        self.fasta.close()

    def _build(self, shared):
        # Interrupted construction is never mistaken for a completed index.
        work = Path(tempfile.mkdtemp(prefix=self.identity + ".pending.", dir=shared))
        db = sqlite3.connect(work / "targets.sqlite")
        raw = duplicates = total_bases = 0
        try:
            db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
                             "PRAGMA cache_size=-65536; PRAGMA temp_store=FILE;"
                             "CREATE TABLE reads (number INTEGER PRIMARY KEY, read_id TEXT, digest TEXT,"
                             " offset INTEGER, length INTEGER, UNIQUE(read_id,digest));"
                             "CREATE TABLE seeds (code INTEGER NOT NULL, number INTEGER NOT NULL);")
            with (work / "targets.fa").open("wb") as fasta, self.pool.open() as source:
                for record in SeqIO.parse(source, "fasta"):
                    raw += 1
                    sequence = str(record.seq).upper()
                    if not sequence or any(c not in "ACGTRYSWKMBDHVN" for c in sequence):
                        raise ValueError(f"Invalid telomere target sequence: {record.id}")
                    digest = hashlib.sha256(sequence.encode()).hexdigest()
                    if db.execute("SELECT 1 FROM reads WHERE read_id=? AND digest=?", (record.id,digest)).fetchone():
                        duplicates += 1
                        continue
                    number = raw
                    fasta.write(f">tel_{number:012d}\n".encode())
                    offset = fasta.tell()
                    fasta.write(sequence.encode()+b"\n")
                    db.execute("INSERT INTO reads VALUES(?,?,?,?,?)", (number,record.id,digest,offset,len(sequence)))
                    codes = {seed_code(sequence[p:p+POLICY["k"]])
                             for p in range(0, len(sequence)-POLICY["k"]+1, POLICY["stride"])}
                    codes.discard(None)
                    db.executemany("INSERT INTO seeds VALUES(?,?)", ((code,number) for code in sorted(codes)))
                    total_bases += len(sequence)
            db.commit()
            # Append postings sequentially, then let SQLite bulk-sort once.
            # Maintaining a key-first B-tree per inserted seed causes severe
            # small random-write latency on shared cluster filesystems.
            db.execute("CREATE UNIQUE INDEX seeds_lookup ON seeds(code,number)")
            db.commit()
            distinct = db.execute("SELECT count(DISTINCT read_id) FROM reads").fetchone()[0]
            records = db.execute("SELECT count(*) FROM reads").fetchone()[0]
            postings = db.execute("SELECT count(*) FROM seeds").fetchone()[0]
            db.close()
            if content_hash(self.pool) != self.source_hash:
                raise ValueError("Telomere pool changed during index construction")
            manifest = {"identity": self.identity, "schema": "telomere-target-index-v2",
                        "source_sha256": self.source_hash, "raw_records": raw,
                        "indexed_records": records, "distinct_read_ids": distinct,
                        "duplicate_records": duplicates, "bases": total_bases, "postings": postings,
                        "builder":"sequential-postings-then-covering-index", "build_cache_mib":64,
                        "files": {name: content_hash(work/name) for name in ("targets.fa","targets.sqlite")}}
            manifest["payload_sha256"] = fingerprint(manifest)
            atomic_json(work / "index.json", manifest)
            if self.directory.exists():
                # Retain incomplete evidence rather than recursively deleting it.
                self.directory.rename(shared / (self.identity+".incomplete."+work.name.rsplit(".",1)[-1]))
            os.replace(work, self.directory)
        finally:
            db.close()

    def candidates(self, keys):
        numbers = set()
        codes = sorted(keys)
        for start in range(0, len(codes), 400):
            chunk = codes[start:start+400]
            statement = "SELECT DISTINCT number FROM seeds WHERE code IN ("+",".join("?" for _ in chunk)+")"
            numbers.update(row[0] for row in self.db.execute(statement, chunk))
        return sorted(numbers)

    def plan(self, ref, keys, end, edge, identity, min_length):
        """Recover the exact legacy batch membership as well as safe survivors.

        Only reachable postings are queried. A legacy sampled hit can be far
        away while the genuine terminal grid anchors are off the sampling phase;
        rescue those cases from the immutable reads, not from an approximate index.
        """
        if not keys:
            return [], set(), None
        n = len(ref)
        shortest, longest = self.db.execute('SELECT min(length), max(length) FROM reads').fetchone()
        if shortest is None:
            return [], set(), None
        if terminal_window(n, shortest, end, edge, identity) == (0, n):
            numbers = self.candidates(keys)
            return numbers, set(numbers), None
        lo, hi = terminal_window(n, longest, end, edge, identity)
        reachable = [(code, pos if end=='L' else n-1-pos) for code,pos in keys.items() if lo<=pos<hi]
        near = set()
        for i in range(0, len(reachable), 350):
            chunk = reachable[i:i+350]
            sql = ('WITH w(code,d) AS (VALUES '+','.join(['(?,?)']*len(chunk))+') '
                   'SELECT DISTINCT s.number FROM w JOIN seeds s ON w.code=s.code '
                   'JOIN reads r ON r.number=s.number WHERE w.d < ?+2*r.length')
            near.update(row[0] for row in self.db.execute(sql, [v for pair in chunk for v in pair]+[edge+2000]))
        words = {ref[p:p+POLICY['k']] for p in keys.values()}
        grid = ReachableGrid(ref, keys, (lo, hi)); numbers = []; possible = set()
        for number, offset, length in self.db.execute('SELECT number,offset,length FROM reads ORDER BY number'):
            self.fasta.seek(offset); seq = self.fasta.read(length).decode()
            if number not in near and not any(seq[p:p+POLICY['k']] in words
                    for p in range(0, length-POLICY['k']+1, POLICY['stride'])):
                continue  # would not have entered any legacy batch
            numbers.append(number)
            if length >= min_length and grid.possible(seq, *terminal_window(n, length, end, edge, identity)):
                possible.add(number)
        return numbers, possible, grid

    def metadata(self, number):
        row = self.db.execute("SELECT * FROM reads WHERE number=?", (number,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown indexed telomere read: {number}")
        return dict(row)

    def record(self, number):
        row = self.metadata(number)
        self.fasta.seek(row["offset"])
        return row,self.fasta.read(row["length"]).decode()

    def batch_plan(self, numbers):
        """Stable numeric batch IDs without materializing the entire FASTA."""
        lengths = dict(self.db.execute('SELECT number,length FROM reads'))
        plan, batch, bases = [], [], 0
        for number in numbers:
            length = lengths[number]
            if batch and (len(batch) >= POLICY['batch_records'] or bases+length > POLICY['batch_bases']):
                plan.append(batch); batch, bases = [], 0
            batch.append(number); bases += length
        if batch: plan.append(batch)
        return plan


def alignment_rank(item):
    a = item["alignment"]
    return (-a["identity"], -min(a["len1"], a["len2"]), item["overhang"],
            item["read_id"], item["digest"], a["s1"], a["e1"], a["s2"], a["e2"])


def candidate_rank(item):
    return (bool(item.get("relaxed")), alignment_rank(item))


def novel_tail(item, sequence):
    cut=item['projected_read_cut']
    return sequence[:cut] if item['alignment']['end_type']=='L' else sequence[cut:]


def _eligible(alignment, reference, query, keys, edge, minimum_length, minimum_identity, *, motif=None, blocks=()):
    a = alignment
    if a["s1"] > a["e1"] or a["s2"] > a["e2"]:
        return None, "inverted_alignment"
    if min(a["len1"], a["len2"]) < minimum_length:
        return None, "short_alignment"
    if a["identity"] < minimum_identity:
        return None, "low_identity"
    end_type = a["end_type"]
    distance = ((a["s1"]-1)+(a["qry_len"]-a["e2"]) if end_type == "L" else
                (a["ref_len"]-a["e1"])+(a["s2"]-1))
    if end_type == "L":
        terminal = a["s1"]-1 <= edge and a["qry_len"]-a["e2"] <= edge
    else:
        terminal = a["ref_len"]-a["e1"] <= edge and a["s2"]-1 <= edge
    ref_gap = a["s1"]-1 if end_type=="L" else a["ref_len"]-a["e1"]
    chain = None
    if not terminal and motif and ref_gap<=edge:
        chain = chained_tail(a, blocks, edge, minimum_identity)
    if not terminal and not chain:
        return None, "nonterminal_alignment"
    k = POLICY["k"]
    anchors = 0
    # A fixed chromosome-coordinate grid is shared by differently trimmed
    # reads; their pool-index sampling phases must not determine corroboration.
    lo, hi = a["s2"]-1, a["e2"]
    grid = POLICY["anchor_grid"]
    first = ((a["s1"]-1+grid-1)//grid)*grid
    for pos in range(first, a["e1"]-k+1, grid):
        word = reference[pos:pos+k]
        code = seed_code(word)
        if code not in keys or keys[code] != pos:
            continue
        found = query.find(word, lo, hi)
        if (found >= 0 and query.find(word, found+1, hi) < 0 and
                abs((found-lo)-(pos-(a["s1"]-1))) <= max(edge, .2*(pos-(a["s1"]-1)))):
            anchors |= 1 << (pos//grid)
    count,span = anchor_stats(anchors)
    weak = count < POLICY["anchor_seeds"] or span < POLICY["anchor_span"]
    if weak and (not motif or not count):
        return None, "insufficient_nonrepeat_anchor"
    if end_type == "R":
        unaligned, rest = reference[a["e1"]:], query[a["e2"]:]
    else:
        unaligned, rest = reference[:a["s1"]-1][::-1], query[:a["s2"]-1][::-1]
    if len(unaligned) > 1000:
        return None, "unprojectable_boundary"
    cut = prefix_projection(unaligned, rest)
    if cut is None:
        return None, "ambiguous_boundary_projection"
    # outward is oriented away from the chromosome for either end. Reversal
    # (not complementation) is sufficient because all same-end targets agree.
    outward = rest[cut:]
    evidence = {}
    if motif:
        tail = outward if end_type=="R" else outward[::-1]
        array = terminal_array(tail, end_type, motif)
        if not array: return None, "no_oriented_terminal_array"
        evidence = {"array":array, "relaxed":bool(chain or weak), "inward_chain":chain or [],
                    "clustered_anchor":weak}
    return {**evidence, "alignment": a, "anchors": anchors, "overhang": distance,
            "outward": outward[:POLICY["support_bases"]*6//5], "novel_bases":len(outward), "projected_read_cut": (a["e2"]+cut if end_type == "R" else a["s2"]-1-cut)}, None


def anchor_stats(mask):
    if not mask:
        return 0,0
    return mask.bit_count(),(mask.bit_length()-(mask & -mask).bit_length())*POLICY["anchor_grid"]+POLICY["k"]


def _support(leader, other, *, distal=None):
    """Read-ID-independent evidence for the same anchor and junction, not polishing."""
    if leader["read_id"] == other["read_id"]:
        return False
    shared = leader["anchors"] & other["anchors"]
    count,span = anchor_stats(shared)
    relaxed = leader.get("relaxed") or other.get("relaxed")
    if not count or (not relaxed and (count < POLICY["anchor_seeds"] or span < POLICY["anchor_span"])):
        return False
    n = min(POLICY["support_bases"], len(leader["outward"]))
    if n and (len(other["outward"]) < n or prefix_projection(
            leader["outward"][:n], other["outward"][:n+max(1,n//5)], unique=False) is None):
        return None
    extra = distal(leader, other) if relaxed and distal is not None else {}
    if relaxed and not extra: return None
    return {**extra, "read_id":other["read_id"], "common_anchor_seeds":count,
            "common_anchor_span":span,
            "junction_bases_tested":n,"minimum_identity":POLICY["support_identity"]}


def resolve_tel_aligner(aligner=None):
    raw = os.environ.get(TEL_ALIGNER_ENV, "minimap2") if aligner is None else aligner
    name = str(raw).strip().lower()
    if not name:
        return "minimap2"
    if name not in ("minimap2", "nucmer"):
        raise ValueError(f"Unsupported telomere aligner: {raw!r}; expected 'minimap2' or 'nucmer'")
    return name


def select_minimap2_preset(read_type=None, preset=None):
    if preset is not None:
        cleaned = str(preset).strip()
        if not cleaned:
            raise ValueError("minimap2 preset must be a non-empty string")
        return cleaned
    if read_type is None:
        return "map-ont"
    normalized = str(read_type).strip().lower()
    if not normalized:
        return "map-ont"
    if normalized not in _READ_TYPE_PRESETS:
        raise ValueError(f"Unsupported telomere read_type: {read_type!r}")
    return _READ_TYPE_PRESETS[normalized]


@lru_cache(maxsize=8)
def minimap2_version(executable, executable_hash):
    result = subprocess.run([executable, "--version"], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=False, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Failed to query minimap2 version ({executable}): {result.stdout.strip()}")
    return result.stdout.strip().splitlines()[0].strip()


def paf_to_coords(source, dest, *, offset=0, window_len=None, full_ref_len=None):
    """Convert PAF alignments to 13-column show-coords -TrHcl coordinates with window lifting."""
    source, dest = Path(source), Path(dest)
    if offset < 0:
        raise ValueError(f"Invalid PAF coordinate offset: {offset}")
    lines = []
    with source.open("r", encoding="utf-8") as inp:
        for line_number, raw in enumerate(inp, 1):
            text = raw.strip()
            if not text:
                continue
            fields = text.split("\t")
            if len(fields) < 12:
                raise ValueError(f"Malformed PAF line at {source}:{line_number}")
            try:
                qname = fields[0]
                qlen, qstart, qend = int(fields[1]), int(fields[2]), int(fields[3])
                strand = fields[4]
                tname = fields[5]
                tlen, tstart, tend = int(fields[6]), int(fields[7]), int(fields[8])
                nmatch, blen = int(fields[9]), int(fields[10])
            except ValueError as error:
                raise ValueError(f"Invalid PAF numeric fields at {source}:{line_number}") from error
            if strand not in ("+", "-"):
                raise ValueError(f"Invalid PAF strand {strand!r} at {source}:{line_number}")
            if window_len is not None and tlen != window_len:
                raise ValueError(f"Invalid window PAF target length: {tlen} != {window_len}")
            ref_len = tlen if full_ref_len is None else full_ref_len
            if offset + tlen > ref_len:
                raise ValueError(f"Out-of-range PAF window: {offset}+{tlen} > {ref_len}")
            if not (0 <= qstart < qend <= qlen and 0 <= tstart < tend <= tlen and blen > 0 and 0 <= nmatch <= blen):
                raise ValueError(f"Inconsistent PAF block coordinates at {source}:{line_number}")
            s1 = tstart + 1 + offset
            e1 = tend + offset
            if strand == "+":
                s2, e2 = qstart + 1, qend
            else:
                s2, e2 = qend, qstart + 1
            len1 = tend - tstart
            len2 = qend - qstart
            identity = min(100.0, max(0.0, 100.0 * nmatch / blen))
            cov1 = 100.0 * len1 / ref_len
            cov2 = 100.0 * len2 / qlen
            lines.append(
                f"{s1}\t{e1}\t{s2}\t{e2}\t{len1}\t{len2}\t{identity:.2f}\t"
                f"{ref_len}\t{qlen}\t{cov1:.2f}\t{cov2:.2f}\t{tname}\t{qname}\n"
            )
    dest.write_text("".join(lines), encoding="utf-8")


class Minimap2TelomereAligner:
    """Receipt-verified minimap2 alignment adapter for telomere target searches."""

    def __init__(self, directory, edge, *, preset=None, read_type=None, threads=1,
                 secondary_num=5, max_occ=100, tools=None):
        if type(edge) is not int or edge < 0:
            raise ValueError("edge must be a nonnegative integer")
        if type(threads) is not int or threads < 1:
            raise ValueError("minimap2 threads must be positive")
        if type(secondary_num) is not int or secondary_num < 0:
            raise ValueError("secondary_num must be a nonnegative integer")
        if type(max_occ) is not int or max_occ < 1:
            raise ValueError("max_occ must be a positive integer")
        self.backend = "minimap2"
        self.directory = Path(directory)
        self.edge = edge
        self.preset = select_minimap2_preset(read_type=read_type, preset=preset)
        self.read_type = read_type
        self.threads = threads
        self.secondary_num = secondary_num
        self.max_occ = max_occ
        executable = (tools or {}).get("minimap2") or shutil.which("minimap2")
        if not executable:
            raise FileNotFoundError("Required telomere alignment tool is unavailable: minimap2")
        resolved = str(Path(executable).resolve())
        digest = content_hash(resolved)
        version = minimap2_version(resolved, digest)
        self.tools = {"minimap2": resolved}
        self.contract = {
            "adapter": "telomere-minimap2-v1",
            "aligner": "minimap2",
            "preset": self.preset,
            "read_type": self.read_type,
            "secondary_num": self.secondary_num,
            "max_occ": self.max_occ,
            "edge": edge,
            "tools": {
                "minimap2": {
                    "path": resolved,
                    "sha256": digest,
                    "version": version,
                }
            },
        }

    def _stage(self, directory, name, command, inputs, output, *, generated=None, transform=None):
        receipt_file = directory / (name + ".json")
        input_stats = [[str(p), fast_file_fingerprint(p)] for p in inputs]
        if receipt_file.exists():
            receipt = read_json(receipt_file)
            if (
                receipt.get("contract") != self.contract
                or receipt.get("command") != command
                or receipt.get("input_stats") != input_stats
                or not output.is_file()
                or receipt.get("output_size") != output.stat().st_size
                or receipt.get("output_stamp") != fast_file_fingerprint(output)
            ):
                raise ValueError(f"Invalid completed overlap stage: {receipt_file}")
            return
        temporary = output.with_name(output.name + ".pending")
        try:
            if transform is not None:
                transform(temporary)
                os.replace(temporary, output)
            else:
                with (directory / (name + ".stderr.log")).open("wb") as errors:
                    if generated is not None:
                        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=errors)
                        os.replace(generated, output)
                    else:
                        with temporary.open("wb") as stream:
                            subprocess.run(command, check=True, stdout=stream, stderr=errors)
                        os.replace(temporary, output)
        finally:
            if temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass
        identity = fingerprint({"contract": self.contract, "name": name,
                                "command": command, "inputs": {str(p): content_hash(p) for p in inputs}})
        atomic_json(receipt_file, {
            "contract": self.contract,
            "command": command,
            "input_stats": input_stats,
            "output_size": output.stat().st_size,
            "output_stamp": fast_file_fingerprint(output),
            "identity": identity,
            "sha256": content_hash(output),
        })


@lru_cache(maxsize=8)
def nucmer_thread_options(executable, executable_hash):
    # MUMmer 4 defaults to the host core count. Endpoint-level parallelism and
    # small candidate batches must not silently consume a whole compute node.
    help_text = subprocess.run([executable,"--help"],stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,check=False,text=True).stdout
    return ["--threads=1"] if "--threads" in help_text else []


def _tandem_consensus(plans, conflicting_ids, end_type):
    """Require one unambiguous breakpoint band, not an identical noisy payload."""
    def molecule_key(read_id):
        name = str(read_id).split()[0]
        parts = name.split("/")
        return "/".join(parts[:2]) if len(parts) >= 3 and parts[1].isdigit() else name

    def rank(plan):
        a = plan["alignment"]
        return (-plan["array"]["distal_array_bp"], -min(a["len1"], a["len2"]),
                -a["identity"], plan["read_id"], plan["number"])

    by_id = {}
    for plan in plans:
        a = plan["alignment"]
        if plan["read_id"] in conflicting_ids or plan["end_type"] != end_type:
            continue
        tip = a["ref_len"] - a["e1"] if end_type == "R" else a["s1"] - 1
        offset = plan["array"]["distal_offset"]
        leader = offset if 0 < offset <= 200 else 0
        # Grafted payload length beyond the replacement cut equals net + tip;
        # trimming a long misassembled tandem tail can yield net <= 0 while still
        # delivering a positive telomere-capped graft after leader trimming.
        novel_outward_bp = plan["net"] + tip
        if (0 < tip <= 25000 and len(set(plan["unique_probes"])) >= 5
                and min(a["len1"], a["len2"]) >= 10000 and a["identity"] >= 98.0
                and plan["array"]["distal_array_bp"] > 0 and novel_outward_bp > leader):
            rid = plan["read_id"]
            if rid not in by_id or rank(plan) < rank(by_id[rid]):
                by_id[rid] = dict(plan, tip_trim_bp=tip, leader_trim_bp=leader)

    # On one reference, differences in tip length equal differences in cut.
    # Reject competing bands and chains whose extremes disagree, rather than
    # letting an arbitrary bin boundary split a real cluster into singletons.
    bands = []
    for plan in sorted(by_id.values(), key=lambda p: p["tip_trim_bp"]):
        if not bands or plan["tip_trim_bp"] - bands[-1][-1]["tip_trim_bp"] > 50:
            bands.append([])
        bands[-1].append(plan)
    supported = [band for band in bands if len({molecule_key(p["read_id"]) for p in band}) >= 2]
    if len(supported) != 1:
        return None
    cluster = supported[0]
    if cluster[-1]["tip_trim_bp"] - cluster[0]["tip_trim_bp"] > 50:
        return None
    ids = sorted(p["read_id"] for p in cluster)
    return dict(min(cluster, key=rank), cluster_supporting_read_ids=ids, delivery="selected")


class TelomereTargets:
    def __init__(self, pool, shared_directory, cache_directory, *, edge=500,
                 minimum_length=10000, minimum_identity=80.0, threads=1, available_threads=None,
                 motif=None, genome=None, chromosome=None, isolated_tandem=False,
                 aligner=None, read_type=None, preset=None):
        self.isolated_tandem = bool(isolated_tandem)
        self.genome=Path(genome).resolve() if genome else None
        self.chromosome=chromosome
        self.motif = motif
        if type(minimum_length) is not int or minimum_length <= 0:
            raise ValueError("Minimum telomere overlap must be a positive integer")
        if not math.isfinite(minimum_identity) or not 0 <= minimum_identity <= 100:
            raise ValueError("Invalid minimum telomere identity")
        if type(edge) is not int or edge < 0:
            raise ValueError("Invalid telomere edge tolerance")
        if type(threads) is not int or threads < 1:
            raise ValueError("Telomere batch threads must be positive")
        self.threads = threads
        self.available_threads = available_threads
        self.index = TargetIndex(pool, shared_directory)
        self.edge, self.minimum_length, self.minimum_identity = edge, minimum_length, minimum_identity
        self.directory = Path(cache_directory).resolve()
        self.aligner_name = resolve_tel_aligner(aligner)
        self.read_type = read_type
        if self.aligner_name == "minimap2":
            self.preset = select_minimap2_preset(read_type=read_type, preset=preset)
            self.aligner = Minimap2TelomereAligner(
                self.directory, edge, preset=self.preset, read_type=read_type, threads=1
            )
            self.thread_options = ["-t", "1"]
            self.extension_limit = 10000
        else:
            self.preset = None
            self.aligner = MummerOverlap(self.directory, edge)
            self.thread_options = nucmer_thread_options(self.aligner.tools["nucmer"],
                                self.aligner.contract["tools"]["nucmer"]["sha256"])
            self.extension_limit = _known_extension_limit(self.aligner.tools['nucmer'],
                                          self.aligner.contract['tools']['nucmer']['sha256'])
        self.contract = {
            "tandem_code": content_hash(Path(__file__).with_name("TandemTail.py")),
            "isolated_tandem": self.isolated_tandem,
            "policy": POLICY,
            "edge": edge,
            "minimum_length": minimum_length,
            "minimum_identity": minimum_identity,
            "index": self.index.identity,
            "motif": motif,
            "genome": content_hash(self.genome) if self.genome else None,
            "chromosome": chromosome,
            "evidence_code": content_hash(TelomereEvidence.__file__),
            "code_sha256": content_hash(__file__),
            "aligner": self.aligner_name,
            "preset": self.preset,
            "read_type": self.read_type,
            "secondary_num": getattr(self.aligner, "secondary_num", None),
            "max_occ": getattr(self.aligner, "max_occ", None),
            "tools": self.aligner.contract["tools"],
        }
        self.aligner.contract = self.contract

    def close(self):
        self.index.close()

    def search(self, sequence_file, end_type):
        if end_type not in ("L","R"):
            raise ValueError("Invalid telomere endpoint")
        if content_hash(self.index.pool) != self.index.source_hash:
            raise ValueError("Telomere target pool changed during search")
        for name, digest in self.index.manifest["files"].items():
            if content_hash(self.index.directory/name) != digest:
                raise ValueError(f"Changed completed telomere index: {name}")
        if self.genome and content_hash(self.genome)!=self.contract["genome"]:
            raise ValueError("Chromosome assignment genome changed")
        query_hash = content_hash(sequence_file)
        with Path(sequence_file).open() as stream:
            records = list(SeqIO.parse(stream, "fasta"))
        if len(records) != 1:
            raise ValueError("Telomere chromosome query must have exactly one sequence")
        reference = str(records[0].seq).upper()
        if not reference or any(c not in "ACGTRYSWKMBDHVN" for c in reference):
            raise ValueError("Invalid telomere chromosome sequence")
        if content_hash(sequence_file) != query_hash:
            raise ValueError("Chromosome query changed during search")
        identity = fingerprint([self.contract, query_hash, end_type])
        root = self.directory / identity
        root.mkdir(parents=True, exist_ok=True)
        receipt_path = root / "search.json"
        with (self.directory / (identity+".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt_path.exists():
                receipt = read_json(receipt_path)
                body = {k:v for k,v in receipt.items() if k != "payload_sha256"}
                if receipt.get("identity") != identity or receipt.get("payload_sha256") != fingerprint(body):
                    raise ValueError("Changed completed telomere search receipt")
                for name,digest in receipt["files"].items():
                    if content_hash(root/name) != digest:
                        raise ValueError(f"Changed completed telomere search artifact: {name}")
                return root, receipt["connection"]
            connection = self._search(root, reference, end_type)
            files = {str(p.relative_to(root)): content_hash(p) for p in root.rglob("*") if p.is_file()}
            receipt = {"identity": identity, "connection": connection, "files": files}
            receipt["payload_sha256"] = fingerprint(receipt)
            atomic_json(receipt_path, receipt)
        return root, connection

    def _search(self, root, reference, end_type):
        keys = query_seeds(reference)
        if self.motif:
            # The old three-anchor/crop-negative certificates do not apply to split reads.
            # Use the union with sampled seed hits (including off-diagonal chains).
            # Rescue locally unique terminal grid hits even when they fall between
            # the read index sampling phases. No per-read prior on split position.
            numbers=self.index.candidates(keys)
            grid=ReachableGrid(reference,keys,(0,len(reference)))
            possible=set()
            for number in numbers:
                _,seq=self.index.record(number)
                if len(seq)<self.minimum_length:continue
                if next(grid.matches(seq,0,len(reference)),None) is not None:possible.add(number)
        else:
            numbers, possible, grid = self.index.plan(reference, keys, end_type, self.edge,
                                                     self.minimum_identity, self.minimum_length)
        query = root / "chromosome.fa"
        query.write_text(">chromosome\n"+reference+"\n")
        certificate = CropCertificate(reference, end_type, self.extension_limit) if grid is not None and not self.motif else None
        rejections = Counter(); record_rejections = {}; eligible = {}
        blocks = batches = refined = cropped = fallbacks = skipped = certified = 0

        from TandemTail import terminal, placed, seal
        from TelomereEvidence import tandem_target, verified_target_sequence

        tract = terminal(reference, end_type) if self.genome and self.motif else None
        inward = None
        tandem_rows = {}
        if tract and tract["status"] == "tract" and len(reference) - tract["length"] >= 10000:
            lo, hi = (tract["end"], len(reference)) if end_type == "L" else (0, tract["start"])
            inward = root / "inward.fa"
            inward.write_text(">chromosome\n" + reference[lo:hi] + "\n")
            inward_bounds = lo, hi

        def align(directory, batch, native_ref, offset, window_len):
            directory.mkdir(exist_ok=True)
            pool = directory / "candidates.fa"
            with pool.open("w") as stream:
                for row,sequence in batch:
                    stream.write(f">tel_{row['number']:012d}\n{sequence}\n")
            _admit_alignment(self.aligner, self.thread_options, directory, native_ref, pool,
                             query, offset, window_len, len(reference))
            coords = directory / 'alignment.coords'
            return coords, [r["number"] for r,_ in batch], offset, window_len

        def parse(artifact, *, tandem_only=False):
            coords, ids, offset, window_len = artifact
            batch = [self.index.record(n) for n in ids]
            blocks = 0; eligible = {}; rejections = Counter(); record_rejections = {}
            metadata = {row['number']:row for row,_ in batch}
            sequences = {row['number']:seq for row,seq in batch}
            by_number = {}
            with coords.open() as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    fields = line.rstrip().split("\t")
                    if len(fields) != 13 or fields[11] != "chromosome" or not fields[12].startswith("tel_"):
                        raise ValueError("Malformed batched telomere coordinates")
                    try:
                        number = int(fields[12][4:])
                        a = dict(zip(("s1","e1","s2","e2","len1","len2"), map(int,fields[:6])))
                        a.update(identity=float(fields[6]), ref_len=int(fields[7]), qry_len=int(fields[8]),
                                 ref_id="chromosome", qry_id=metadata[number]["read_id"], end_type=end_type)
                    except (KeyError,ValueError) as error:
                        raise ValueError("Invalid batched telomere alignment") from error
                    if (not math.isfinite(a["identity"]) or not 0 <= a["identity"] <= 100 or
                            a["ref_len"] != len(reference) or a["qry_len"] != metadata[number]["length"] or
                            any(not offset < a[k] <= offset+window_len for k in ("s1","e1")) or
                            any(not 1 <= a[k] <= a["qry_len"] for k in ("s2","e2")) or
                            a["len1"] != abs(a["e1"]-a["s1"])+1 or a["len2"] != abs(a["e2"]-a["s2"])+1):
                        raise ValueError("Inconsistent batched telomere coordinates")
                    blocks += 1
                    by_number.setdefault(number,[]).append(a)
            for number, alignments in by_number.items():
                evidence = {"motif": self.motif, "blocks": alignments} if self.motif else {}
                for a in alignments:
                    if tandem_only:
                        item = tandem_target(reference, sequences[number], a, self.motif, self.edge)
                        if item:
                            item.update(read_id=metadata[number]["read_id"], number=number)
                            tandem_rows.setdefault(number, []).append(item)
                        continue
                    item, reason = _eligible(a, reference, sequences[number], keys, self.edge, self.minimum_length,
                                             self.minimum_identity, **evidence)
                    if item is None:
                        rejections[reason] += 1
                        record_rejections.setdefault(number,set()).add(reason)
                        continue
                    item.update(metadata[number])
                    if number not in eligible or candidate_rank(item) < candidate_rank(eligible[number]):
                        eligible[number] = item
            return eligible, rejections, record_rejections, blocks

        def run_batch(batch_number, batch):
            selected = [(r,seq) for r,seq in batch if r['number'] in possible]
            if not selected:
                return None
            directory = root / f"batch-{batch_number:06d}"
            lo, hi = terminal_window(len(reference), max(r['length'] for r,_ in selected),
                                     end_type, self.edge, self.minimum_identity)
            if inward:
                # Full-context alignments take precedence over tandem replacement.
                # Lift inward-seed coordinates BEFORE filtering; never compare
                # or score them in a truncated chromosome coordinate system.
                a, b = inward_bounds
                extra = align(directory.with_name(directory.name + "-inward"), selected, inward, a, b - a)
                return (align(directory,selected,query,0,len(reference)),extra),'tandem'
            if self.motif or hi-lo == len(reference):
                return align(directory, selected if self.motif else batch, query, 0, len(reference)), 'full'
            # No speculative double native run. If the original seed/extension
            # context cannot be certified, retain the complete legacy batch.
            if certificate.permits(batch, lo, hi):
                cohort, mode = batch, 'window'
            elif any(grid.compatible_diagonal(seq,
                    terminal_window(len(reference), r['length'], end_type, self.edge, self.minimum_identity),
                    len(reference), end_type, self.edge, self.minimum_length) for r,seq in selected):
                return align(directory, batch, query, 0, len(reference)), 'fallback'
            else:
                cohort, mode = selected, 'certified_negative'
            directory.mkdir(exist_ok=True)
            window = directory / 'terminal.fa'
            window.write_text('>chromosome\n'+reference[lo:hi]+'\n')
            return align(directory, cohort, window, lo, hi-lo), mode

        # Workers run disjoint native stages. The owner reads FASTA/SQL,
        # parses coords, resolves ties and aggregates evidence in batch order.
        def collect(result):
            nonlocal blocks, batches, refined, cropped, fallbacks, skipped, certified
            if result is None:
                skipped += 1
                return
            artifact, mode = result
            if mode=='tandem':
                artifact,extra=artifact
                parse(extra,tandem_only=True)
            items, reasons, by_record, count = parse(artifact)
            if not items.keys() <= possible or (mode == 'certified_negative' and items):
                raise ValueError('Reachability certificate contradicted by native coordinates')
            size = len(artifact[1]); cropped += size if mode in ('window','certified_negative') else 0
            fallbacks += mode == 'fallback'; certified += mode == 'certified_negative'
            eligible.update(items); rejections.update(reasons); record_rejections.update(by_record)
            blocks += count; batches += 1; refined += size
        plan = self.index.batch_plan(numbers)
        workers = min(self.threads, max(1, len(plan)))
        # Release a native slot on ANY completion; do not idle behind a slow
        # first batch. Finished out-of-order results contain paths/IDs, not reads.
        active, ready = {}, {}
        launch = reduce = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while reduce < len(plan):
                grant = self.available_threads() if self.available_threads else workers
                while launch < len(plan) and len(active) < min(workers, max(1, grant)):
                    ids = plan[launch]
                    if any(n in possible for n in ids):
                        batch = [self.index.record(n) for n in ids]
                        active[pool.submit(run_batch, launch+1, batch)] = launch
                    else:
                        ready[launch] = None
                    launch += 1
                while reduce in ready:
                    collect(ready.pop(reduce)); reduce += 1
                if active:
                    done, _ = wait(active, timeout=1 if self.available_threads else None,
                                   return_when=FIRST_COMPLETED)
                    for f in done:
                        ready[active.pop(f)] = f.result()
        if any(item.get('relaxed') for item in eligible.values()):
            all_probes=set()
            for item in eligible.values():
                if item.get('relaxed'):
                    seq=self.index.record(item['number'])[1]
                    item['probes']=locus_probes(item,seq,reference,POLICY['anchor_grid'])
                    all_probes.update(item['probes'])
                    item['chain_probes']=chain_probes(item,seq,reference)
                    for group in item['chain_probes']:all_probes.update(group)
            unique=unique_on_chromosome(self.genome,self.chromosome,all_probes)
            for number,item in list(eligible.items()):
                if not item.get('relaxed'):continue
                item['unique_locus_probes']=sorted(unique.intersection(item['probes']))
                item['chain_loci']=[sorted(unique.intersection(g)) for g in item['chain_probes']]
                if not item['unique_locus_probes'] or not all(item['chain_loci']):
                    del eligible[number];record_rejections.setdefault(number,set()).add('unverified_genomic_locus')
                    rejections['unverified_genomic_locus']+=1
        ranked = sorted(eligible.values(), key=candidate_rank)
        def tail(item): return novel_tail(item, self.index.record(item['number'])[1])
        def distal(leader, other):
            if 'landmarks' not in leader:
                leader['landmarks']=landmarks(tail(leader),end_type,reference)
            # A relaxed witness must independently carry this same composite marker.
            lp=leader.get('unique_locus_probes') or other.get('unique_locus_probes',[])
            for it in (leader,other):
                if not it.get('unique_locus_probes'):
                    lp=set(lp).intersection(locus_probes(it,self.index.record(it['number'])[1],reference,POLICY['anchor_grid']))
                else:lp=set(lp).intersection(it['unique_locus_probes'])
            if not lp:return None
            seq=tail(other)
            return relaxed_witness(leader['landmarks'],seq if end_type=='L' else seq[::-1])
        winner = None
        attempted = []
        for item in ranked:
            witnesses = []
            seen = {item["read_id"]}
            for other in ranked:
                support = _support(item,other,distal=distal) if other["read_id"] not in seen else None
                if support:
                    witnesses.append(support)
                    seen.add(other["read_id"])
                    if not self.motif and len(seen) >= POLICY["min_support"]:
                        break
            attempted.append({"read_id":item["read_id"],"number":item["number"],
                              "status":"supported" if len(seen)>=POLICY["min_support"] else "insufficient_support",
                              "supporting_read_ids":sorted(seen),"witnesses":witnesses,"support_is_lower_bound":True})
            if len(seen) >= POLICY["min_support"]:
                winner = item
                break
        statuses = {row["number"]:row["status"] for row in attempted}
        with (root / "candidates.tsv").open("w", newline="") as stream:
            writer = csv.writer(stream,delimiter="\t")
            writer.writerow(["read_id","record","identity","effective_overlap","endpoint_overhang",
                             "anchor_seeds","anchor_span","tel_read_tail_bases","status","reasons"])
            for number in numbers:
                item = eligible.get(number)
                writer.writerow([self.index.metadata(number)["read_id"],number,
                    item["alignment"]["identity"] if item else "",min(item["alignment"]["len1"],item["alignment"]["len2"]) if item else "",
                    item["overhang"] if item else "",*(anchor_stats(item["anchors"]) if item else ("","")),
                    item["novel_bases"] if item else "",statuses.get(number,"ranked_below_winner" if item and winner else "alignment_rejected"),
                    (";".join(sorted(record_rejections.get(number,()))) or ("unreachable_anchor_grid" if number not in possible else "")) if not item else ""])
        reason = ("connected" if winner else "insufficient_read_support" if ranked else
                  "no_eligible_alignment" if numbers else "no_sampled_nonrepeat_anchor")
        best_support = (attempted[-1] if winner else max(attempted,
                        key=lambda row:len(row["supporting_read_ids"]),default=None))
        strategy = (
            "v4-full-context-locus-verified"
            if self.motif
            else (
                "certified-terminal-grid-ordered-batched-minimap2"
                if self.aligner_name == "minimap2"
                else "certified-terminal-grid-ordered-batched-mummer"
            )
        )
        diagnostics = {"schema":"telomere-target-search-v2","strategy":strategy,
            "aligner":self.aligner_name,"aligner_preset":self.preset,"read_type":self.read_type,
            "aligner_tools":self.aligner.contract["tools"],
            "policy":POLICY,"end_type":end_type,"pool_sha256":self.index.source_hash,"index_identity":self.index.identity,
            "pool_records":self.index.manifest["raw_records"],"indexed_records":self.index.manifest["indexed_records"],
            "distinct_read_ids":self.index.manifest["distinct_read_ids"],"query_bases":len(reference),
            "query_anchor_keys":len(keys),"retrieved_records":len(numbers),"refined_records":refined, "reachable_records":len(possible),
            "skipped_batches":skipped,"cropped_records":cropped,"full_context_fallback_batches":fallbacks,
            "certified_crop_negatives":certified,
            "alignment_blocks":blocks,"alignment_batches":batches,"eligible_records":len(ranked),"rejection_counts":dict(rejections),
            "candidate_cap":None,"global_grouping":False,"target_extension":False,
            "selection_scope":"all_index_retrieved_records_with_qualifying_anchor_and_read_support",
            "reason":reason,"winner_read_id":winner["read_id"] if winner else None,
            "support_checks":len(attempted),"supporting_read_ids":best_support["supporting_read_ids"] if best_support else [],
            "support_candidate_read_id":best_support["read_id"] if best_support else None,
            "support_count_lower_bound":len(best_support["supporting_read_ids"]) if best_support else 0,
            "selected_tail_bases":winner["novel_bases"] if winner else 0,
            "junction_bases_tested":min(POLICY["support_bases"],winner["novel_bases"]) if winner else 0,
            "support_covers":"common_nonrepeat_anchor_and_junction_proximal_sequence_not_full_telomere_length",
            "chromosome_sequence_retained":True}
        single = None
        if self.motif and not winner and ranked and not ranked[0]['relaxed']:
            item = ranked[0]
            a=item['alignment']
            if min(a['len1'],a['len2'])>=10000 and a['identity']>=80 and item['overhang']<=1000 and max(
                    (a['s1']-1,a['qry_len']-a['e2']) if end_type=='L' else (a['ref_len']-a['e1'],a['s2']-1))<=500:
                ext=tail(item)
                trim=item['array']['distal_offset']
                trim=trim if 0<trim<=200 else 0
                if trim:ext=ext[trim:] if end_type=='L' else ext[:-trim]
                (root/'single-best.fa').write_text('>chromosome_linked\n'+(ext+reference if end_type=='L' else reference+ext)+'\n')
                single={'method':'direct_single_best','support_tier':'single_molecule_best','read_id':item['read_id'],
                        'alignment':a,'novel_bases':len(ext),'leader_trim_bp':trim,'array':item['array'],'support_count_lower_bound':1,'supporting_read_ids':[item['read_id']]}
        if winner and self.motif:
            chosen=tail(winner); witnesses=set(best_support['supporting_read_ids'])-{winner['read_id']}
            offset=winner['array']['distal_offset']; trim=0
            if 0<offset<=200:
                # Include motif context; a short coincidental leader alone is not a witness.
                n=offset+len(self.motif)*5
                prefix=(chosen[:n] if end_type=='L' else chosen[-n:])
                match=lambda s: s.startswith(prefix) if end_type=='L' else s.endswith(prefix)
                if not any(match(tail(other)) for other in ranked if other['read_id'] in witnesses):trim=offset
            diagnostics.update(support_tier='multi_molecule',inward_chain=winner['inward_chain'],
                               clustered_anchor=winner['clustered_anchor'],chain_loci=winner.get('chain_loci',[]),leader_trim_bp=trim,
                               representative_read=winner['read_id'],array=winner['array'],unique_locus_probes=winner.get('unique_locus_probes',[]),
                               supporting_tail_lengths_bp={i['read_id']:i['novel_bases'] for i in ranked if i['read_id'] in witnesses},
                               selected_tail_bases=len(chosen)-trim)
        certified = []
        conflicting_ids = set()
        if tandem_rows:
            words = {
                w for rows in tandem_rows.values() for item in rows for _, w in item["certificate"]["probes"]
            }
            unique = unique_on_chromosome(self.genome, self.chromosome, words)
            for number, rows in sorted(tandem_rows.items()):
                valid = {}
                for it in rows:
                    probes = it["certificate"]["probes"]
                    if placed(probes, unique):
                        it["unique_probes"] = [w for _, w in probes if w in unique]
                        key = (it["payload_sha256"], it["certificate"]["ref_cut"])
                        valid[key] = it
                if len(valid) == 1:
                    certified.append(next(iter(valid.values())))
                elif valid:
                    conflicting_ids.add(rows[0]["read_id"])
        groups = {}
        for it in certified:
            groups.setdefault(it["payload_sha256"], []).append(it)
        # Exact allele incl. copy number; don't count repeated read IDs or
        # disagreeing haplotypes as corroboration. Never promote a singleton.
        denominator = len({self.index.metadata(n)["read_id"] for n in possible})
        alleles = {(p["read_id"], p["payload_sha256"], p["certificate"]["ref_cut"]) for p in certified}
        allele_counts = Counter(rid for rid, _, _ in alleles)
        conflicting_ids.update(rid for rid, n in allele_counts.items() if n > 1)
        for group in groups.values():
            ids = sorted({i["read_id"] for i in group} - conflicting_ids)
            for it in group:
                it.update(
                    supporting_read_ids=ids,
                    spanning_molecules=denominator,
                    baseline_sha256=self.contract["genome"],
                    delivery="diagnostic_only",
                )
        isolated = None
        if self.isolated_tandem and not winner and not single:
            isolated = _tandem_consensus(certified, conflicting_ids, end_type)
        if isolated:
            ids = isolated["cluster_supporting_read_ids"]
            _, seq = self.index.record(isolated["number"])
            linked = verified_target_sequence(isolated, reference, seq)
            linker = root / "linker.fa"
            linker.write_text(">chromosome_linked\n" + linked + "\n")
            for it in certified:
                if it["number"] == isolated["number"]:
                    it.update(isolated)
            diagnostics.update(
                reason="connected", method="isolated_tandem_replacement", winner_read_id=isolated["read_id"],
                representative_read=isolated["read_id"], support_candidate_read_id=isolated["read_id"],
                support_tier="multi_molecule", supporting_read_ids=ids, support_count_lower_bound=len(ids),
                support_covers="chromosome_unique_tandem_breakpoint_not_exact_payload",
                chromosome_sequence_retained=False, tip_trim_bp=isolated["tip_trim_bp"],
                leader_trim_bp=isolated["leader_trim_bp"], array=isolated["array"],
                selected_tail_bases=len(linked) - len(reference) + isolated["tip_trim_bp"],
                unique_locus_probes=isolated["unique_probes"],
            )
        atomic_json(
            root / "tandem-alternatives.json",
            dict(schema="telomere-tandem-v1", plans=certified, sha256=seal(certified)),
        )
        diagnostics['tandem_alternatives']=len(certified)
        atomic_json(root / "connection-diagnostics.json",diagnostics)
        atomic_json(root / "connection-support.json",{"schema":"telomere-support-v1","attempted":attempted,"deferred_clean_candidate":single})
        if isolated:
            return dict(
                success=True,
                method="isolated_tandem_replacement",
                support_tier="multi_molecule",
                read_id=isolated["read_id"],
                alignment=isolated["alignment"],
                linker_file=str(linker),
                checked_reads=len(numbers),
                total_reads=self.index.manifest["raw_records"],
                support_count_lower_bound=len(ids),
                supporting_read_ids=ids,
                novel_bases=len(linked) - len(reference),
                tip_trim_bp=isolated["tip_trim_bp"],
                leader_trim_bp=isolated["leader_trim_bp"],
                tandem_plan=isolated,
            )
        if not winner:
            return None
        _, selected_sequence = self.index.record(winner["number"])
        cut = winner["projected_read_cut"]
        outward = selected_sequence[cut:] if end_type == "R" else selected_sequence[:cut][::-1]
        if diagnostics.get("leader_trim_bp"): outward=outward[:-diagnostics["leader_trim_bp"]]
        linked = reference+outward if end_type == "R" else outward[::-1]+reference
        linker = root / "linker.fa"
        linker.write_text(">chromosome_linked\n"+linked+"\n")
        return {"success":True,"support_tier":"multi_molecule","read_id":winner["read_id"],"alignment":winner["alignment"],
                "linker_file":str(linker),"checked_reads":len(numbers),"total_reads":self.index.manifest["raw_records"],
                "support_count_lower_bound":diagnostics["support_count_lower_bound"],
                "supporting_read_ids":diagnostics["supporting_read_ids"],"novel_bases":len(outward),
                "diagnostics":diagnostics}


def publish_check(targets, sequence_file, end_type, directory, round_number):
    """Publish portable per-attempt evidence; verify completed copies on resume."""
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    receipt_path = directory / "telomere-check.json"
    if not receipt_path.exists() and any(directory.glob("*.check.log")):
        raise ValueError("Legacy telomere connection check; use a new output directory")
    if round_number != 0 and getattr(targets, 'isolated_tandem', False):
        raise ValueError('Tandem replacement requires the original round-zero seed')
    root, connection = targets.search(sequence_file, end_type)
    identity = fingerprint([root.name, round_number])
    if receipt_path.exists():
        receipt = read_json(receipt_path)
        body = {k:v for k,v in receipt.items() if k != "payload_sha256"}
        if receipt.get("identity") != identity or receipt.get("payload_sha256") != fingerprint(body):
            raise ValueError("Changed published telomere check contract")
        for name,digest in receipt["files"].items():
            if content_hash(directory/name) != digest:
                raise ValueError(f"Changed published telomere evidence: {name}")
        return receipt["connection"]
    names = ["connection-diagnostics.json","connection-support.json","candidates.tsv"]
    if (root/"tandem-alternatives.json").is_file(): names.append("tandem-alternatives.json")
    if round_number==0 and read_json(root/"connection-support.json").get("deferred_clean_candidate"):
        names.append("single-best.fa")
    for name in names:
        shutil.copyfile(root/name,directory/name)
    if connection:
        name = "direct.linker.fa" if round_number == 0 else f"round{round_number}.linker.fa"
        shutil.copyfile(root/"linker.fa",directory/name)
        names.append(name)
        connection = dict(connection,linker_file=str(directory/name),
                          diagnostics_file=str(directory/"connection-diagnostics.json"))
    receipt = {"schema":"telomere-check-v1","identity":identity,"connection":connection,
               "files":{name:content_hash(directory/name) for name in names}}
    if connection and connection.get("method") == "isolated_tandem_replacement":
        receipt["connection_info"] = connection
    receipt["payload_sha256"] = fingerprint(receipt)
    atomic_json(receipt_path,receipt)
    return connection


def check_log_lines(diagnostics):
    """Plain-text companion to the machine-readable report, including negatives."""
    d = diagnostics
    return (f"Search Strategy: {d['strategy']}\n"
            f"Pool Records: {d['pool_records']}\n"
            f"Distinct Read IDs: {d['distinct_read_ids']}\n"
            f"Retrieved Records: {d['retrieved_records']}\n"
            f"Refined Records: {d['refined_records']}\n"
            f"Eligible Records: {d['eligible_records']}\n"
            f"Candidate Cap: None\nGlobal Target Grouping: No\nTarget Extension: No\n"
            f"Connection Decision: {d['reason']}\n"
            f"Supporting Reads (at least): {d['support_count_lower_bound']}\n"
            f"Selected Tel-Read Tail: {d['selected_tail_bases']} bp\n"
            f"Outward Junction Bases Tested: {d['junction_bases_tested']} bp\n"
            f"Support Scope: {d['support_covers']}\n"
            f"Chromosome Sequence Retained At Join: {'Yes' if d['chromosome_sequence_retained'] else 'No'}\n"
            f"Evidence: connection-diagnostics.json, connection-support.json, candidates.tsv\n")


def _admit_alignment(aligner, thread_options, directory, native_ref, pool, query, offset, window_len, ref_len):
    class MissingStage(Exception):
        pass

    def verify(directory, name, command, inputs, output, **_):
        path = directory / (name + '.json')
        if not path.exists():
            raise MissingStage
        receipt = read_json(path)
        identity = fingerprint(dict(contract=aligner.contract, name=name, command=command,
                                    inputs={str(p):content_hash(p) for p in inputs}))
        if not output.is_file() or receipt.get('identity') != identity or receipt.get('sha256') != content_hash(output):
            raise ValueError(f'Invalid completed overlap stage: {path}')
    try:
        _align_stages(aligner, thread_options, directory, native_ref, pool, query,
                      offset, window_len, ref_len, stage=verify)
        return
    except MissingStage:
        pass  # Only a verified miss enters resource admission.
    client = BrokerClient.from_env()
    if client is None:
        _align_stages(aligner, thread_options, directory, native_ref, pool,
                      query, offset, window_len, ref_len)
    else:
        # One CPU for this batch, not a second lease for the enclosing end.
        # Run the original cached stages in their own supervised group.
        spec = [aligner.tools, aligner.contract, thread_options,
                str(directory), str(native_ref), str(pool), str(query), offset, window_len, ref_len]
        cmd = [sys.executable, __file__, 'align-batch', json.dumps(spec)]
        peak = (512 << 20) + 48 * (native_ref.stat().st_size + pool.stat().st_size)
        code, _ = client.run_supervised(cmd, req_dict=request('tel-alignment', directory, 1, peak),
                                        env=dict(os.environ, OPENBLAS_NUM_THREADS='1'))
        if code:
            raise subprocess.CalledProcessError(code, cmd[:3])


def _is_minimap2_aligner(aligner):
    if getattr(aligner, "backend", None) == "minimap2":
        return True
    tools = getattr(aligner, "tools", {}) or {}
    return "minimap2" in tools and "nucmer" not in tools


def _align_stages(aligner, thread_options, directory, native_ref, pool, query, offset, window_len, ref_len, stage=None):
    validate_only = stage is not None
    stage = stage or aligner._stage
    if _is_minimap2_aligner(aligner):
        paf = directory / "alignment.paf"
        coords = directory / "alignment.coords"
        preset = getattr(aligner, "preset", None) or aligner.contract.get("preset") or "map-ont"
        secondary_num = getattr(aligner, "secondary_num", None)
        if secondary_num is None:
            secondary_num = aligner.contract.get("secondary_num", 5)
        max_occ = getattr(aligner, "max_occ", None)
        if max_occ is None:
            max_occ = aligner.contract.get("max_occ", 100)
        sec_opts = ["--secondary=no"] if secondary_num == 0 else ["-N", str(secondary_num)]
        mm2_cmd = [
            aligner.tools["minimap2"],
            "-x", preset,
            "-c",
            "-v", "1",
            "-f", str(max_occ),
            *sec_opts,
            *thread_options,
            str(native_ref),
            str(pool),
        ]
        stage(directory, "minimap2", mm2_cmd, [native_ref, pool], paf)
        coords_cmd = [
            "paf-to-coords",
            f"--offset={offset}",
            f"--window-len={window_len}",
            f"--ref-len={ref_len}",
            str(paf),
        ]
        stage(
            directory,
            "coords",
            coords_cmd,
            [paf],
            coords,
            transform=lambda dest: paf_to_coords(
                paf, dest, offset=offset, window_len=window_len, full_ref_len=ref_len
            ),
        )
        return
    out = directory / "alignment"
    delta = directory / "alignment.delta"
    filtered = directory / "alignment.filtered.delta"
    coords = directory / "alignment.coords"
    stage(directory, "nucmer", [aligner.tools["nucmer"], *thread_options, "-c","90","-l","40",
        "-p",str(out),str(native_ref),str(pool)], [native_ref,pool], delta, generated=delta)
    if window_len != ref_len:
        lifted = directory / 'alignment.full-coordinates.delta'
        if validate_only:
            if (directory/'delta-filter.json').exists():
                with tempfile.TemporaryDirectory(dir=directory) as tmp:
                    expected = Path(tmp)/'lifted.delta'
                    lift_delta(delta, expected, query, pool, offset, window_len, ref_len)
                    if content_hash(expected) != content_hash(lifted):
                        raise ValueError('Cached lifted delta changed')
        elif lifted.is_file() and (directory/'delta-filter.json').exists():
            # Preserve an already-verified lifted delta so resuming a later stage
            # (e.g. show-coords) does not bump its mtime_ns and invalidate delta-filter's receipt.
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                expected = Path(tmp)/'lifted.delta'
                lift_delta(delta, expected, query, pool, offset, window_len, ref_len)
                if content_hash(expected) != content_hash(lifted):
                    raise ValueError('Cached lifted delta changed')
        else:
            pending_lifted = lifted.with_name(lifted.name + '.pending')
            try:
                lift_delta(delta, pending_lifted, query, pool, offset, window_len, ref_len)
                os.replace(pending_lifted, lifted)
            finally:
                if pending_lifted.exists():
                    try:
                        pending_lifted.unlink()
                    except OSError:
                        pass
        delta = lifted
    stage(directory, "delta-filter", [aligner.tools["delta-filter"],"-m",str(delta)], [delta], filtered)
    stage(directory, "coords", [aligner.tools["show-coords"],"-TrHcl",str(filtered)], [filtered], coords)


if __name__ == '__main__' and sys.argv[1:2] == ['align-batch']:
    tools, contract, options, directory, ref, pool, query, offset, length, ref_len = json.loads(sys.argv[2])
    # _stage only needs the exact original tool contract for receipt validation.
    if "minimap2" in tools and "nucmer" not in tools:
        aligner = Minimap2TelomereAligner.__new__(Minimap2TelomereAligner)
        aligner.backend = "minimap2"
        aligner.preset = contract.get("preset") or "map-ont"
        aligner.secondary_num = contract.get("secondary_num", 5)
        aligner.max_occ = contract.get("max_occ", 100)
    else:
        aligner = MummerOverlap.__new__(MummerOverlap)
    aligner.tools, aligner.contract = tools, contract
    _align_stages(aligner, options, Path(directory), Path(ref), Path(pool), Path(query), offset, length, ref_len)
