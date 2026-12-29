"""Boundary-aware junction composition and conservative read-backed end edits.

Assembly overlap is connection evidence, not authority to replace an original
contig. Map the original boundaries, retain original cores, and record every
proposed end edit separately from newly recovered gap sequence.
"""
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import replace
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import uuid

from DirectBridge import WING_MINIMIZER_BOUNDS
from ExtensionFamilies import Version, atomic_json, fingerprint, read_json

POLICY = {"repair_window": 2000, "min_support": 5, "min_fraction": 0.8,
          "min_mapq": 20, "anchor": 500, "read_margin": 200,
          "min_boundary_identity": 95.0, "projection_padding": 32,
          "projection_max_context_edits": 4, "projection_ont_max_context_edits": 6,
          "version": "bounded-read-backed-v4"}
CS = re.compile(r"(:[0-9]+|=[A-Za-z]+|\*[A-Za-z]{2}|\+[A-Za-z]+|-[A-Za-z]+)")


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def sequence(path):
    from FamilyOverlap import read_sequence
    return read_sequence(path)


def operations(cs):
    """Yield target/query consumption, preserving alleles from a long cs tag."""
    tokens = CS.findall(cs)
    if "".join(tokens) != cs:
        raise ValueError("Unsupported or malformed cs alignment")
    for token in tokens:
        op, text = token[0], token[1:].upper()
        if op == ":":
            yield "=", int(text), int(text), "", ""
        elif op == "=":
            yield "=", len(text), len(text), text, text
        elif op == "*":
            yield "X", 1, 1, text[0], text[1]
        elif op == "+":
            yield "I", 0, len(text), "", text
        else:
            yield "D", len(text), 0, text, ""


def paf_records(path, *, window=None, windows=None, require_cs=True, min_mapq=0, min_identity=0,
                primary_only=False, keep_filtered_primary=False):
    """Validate row headers and required tags; decode cs only for usable hits.

    Seam witnesses veto duplicate primaries *before* quality filtering. Keep
    those primary headers on request, without constructing their edit paths.
    """
    if window is not None and windows is not None:
        raise ValueError("Specify at most one of window or windows")
    if window is not None:
        windows = (window,)
    with open(path) as stream:
        for line in stream:
            if not line.strip():
                continue
            row = line.rstrip().split("\t")
            if len(row) < 12:
                raise ValueError("Malformed junction PAF")
            qlen, qs, qe = map(int, row[1:4])
            tlen, ts, te, matches, block, mapq = map(int, row[6:12])
            if not (0 <= qs < qe <= qlen and 0 <= ts < te <= tlen and
                    0 <= matches <= block and row[4] in ("+", "-")):
                raise ValueError("Inconsistent junction PAF coordinates")
            primary, cs_tag = True, None
            for item in row[12:]:
                if item.startswith("tp:"):
                    primary = item.split(":", 2)[-1] == "P"
                elif require_cs and item.startswith("cs:Z:"):
                    cs_tag = item
            if require_cs and (not cs_tag or len(cs_tag) == 5):
                raise ValueError("Junction PAF lacks its required cs alignment")
            if primary_only and not primary:
                continue
            if windows is not None and not any(te >= lo and ts <= hi for lo, hi in windows):
                continue
            identity = matches / block if block else 0
            ops = None
            if mapq < min_mapq or identity < min_identity:
                if not (keep_filtered_primary and primary):
                    continue
            elif require_cs:
                ops = list(operations(cs_tag[5:]))
                if sum(x[1] for x in ops) != te-ts or sum(x[2] for x in ops) != qe-qs:
                    raise ValueError("Junction cs does not reconstruct PAF spans")
            yield {"name": row[0], "qlen": qlen, "qs": qs, "qe": qe,
                   "strand": row[4], "target": row[5], "tlen": tlen, "ts": ts, "te": te,
                   "mapq": mapq, "identity": identity,
                   "primary": primary, "ops": ops}


def _screen_candidates(lines, window, offset, min_span, min_mapq, limit, pad=0, *, targets=None):
    """Stream top K per slice, then fairly share K distinct names across slices."""
    slices = targets if targets is not None else {None: (window, offset)}
    ranked = {key: {} for key in slices}
    for line in lines:
        if not line.strip():
            continue
        row = line.split("\t", 12)
        if len(row) < 12:
            raise ValueError("Malformed junction screen PAF")
        key = row[5] if targets is not None else None
        if key not in slices:
            raise ValueError("Unexpected junction screen target")
        (lo, hi), offset = slices[key]
        best = ranked[key]
        ts, te, matches, block, mapq = map(int, row[7:12])
        if te - ts < min_span or te + offset < lo - pad or ts + offset > hi + pad:
            continue
        span = max(0, min(te + offset, hi) - max(ts + offset, lo))
        # A unique extension outside the slice can break a MAPQ=0 tie on
        # the full target. Neither MAPQ nor the coarse minimizer fraction is
        # a lossless exclusion gate, even after hundreds of high-MAPQ hits.
        name = row[0]
        rank = (mapq < min_mapq, -span, -(te-ts), -matches / max(1, block), name)
        if name not in best or rank < best[name]:
            best[name] = rank
        # A discarded rank cannot re-enter the top K unless a better hit
        # arrives. Batch pruning keeps memory bounded even for split reads.
        if len(best) >= 2 * limit:
            ranked[key] = {r[-1]: r for r in sorted(best.values())[:limit]}
    # Coordinate order breaks ties for an odd budget. Skip shared names
    # without charging twice; exhausted slices lend their remaining slots.
    queues = [iter(sorted(best.values())[:limit]) for best in ranked.values()]
    selected = set()
    while len(selected) < limit:
        before = len(selected)
        for queue in queues:
            for *_, name in queue:
                if name not in selected:
                    selected.add(name)
                    break
            if len(selected) == limit:
                break
        if len(selected) == before:
            break
    return selected


def _merge_windows(windows, pad):
    merged = []
    for lo, hi in windows:
        if merged and lo - pad <= merged[-1][1] + pad:
            merged[-1] = (merged[-1][0], max(hi, merged[-1][1]))
        else:
            merged.append((lo, hi))
    return merged


def _seam_window(length, cut, probes=()):
    lo, hi = cut - 5000, cut + 5000
    for offset, _ in probes or ():
        lo = min(lo, cut + offset - 100)
        hi = max(hi, cut + offset + 131)
    return max(0, lo), min(length, hi)


_CACHE_LOCK_STRIPES = tuple(threading.Lock() for _ in range(64))
_FLOCK_UNSUPPORTED_ERRNOS = frozenset(
    code for code in (errno.ENOLCK, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP), errno.ENOSYS)
)
_CACHE_READONLY_ERRNOS = frozenset({errno.EACCES, errno.EROFS, errno.EPERM, errno.ENOENT, errno.ENOTDIR})


@contextlib.contextmanager
def _cache_lock(lock_path, mode):
    """Serialize per-key cache access; degrade cleanly on lockless or read-only filesystems."""
    stripe = _CACHE_LOCK_STRIPES[hash(str(lock_path)) & 63]
    with stripe:
        lock = None
        try:
            lock = lock_path.open("a+b")
            try:
                fcntl.flock(lock, mode)
            except OSError as exc:
                if exc.errno not in _FLOCK_UNSUPPORTED_ERRNOS:
                    raise
        except OSError as exc:
            if lock is not None:
                lock.close()
                lock = None
            if exc.errno not in _CACHE_READONLY_ERRNOS:
                raise
        try:
            yield lock is not None
        finally:
            if lock is not None:
                lock.close()


def _atomic_link_or_copy(source, destination):
    tmp = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}.pending")
    try:
        try:
            os.link(source, tmp)
        except OSError:
            shutil.copy2(source, tmp)
        tmp.replace(destination)
    finally:
        tmp.unlink(missing_ok=True)


def _mapper_kwargs(threads):
    # The managed mapper normally re-evaluates the *whole gap* grant at
    # launch. A pre-split share must not grow back to that total per child.
    # Keep broker credentials/admission intact and never mutate os.environ.
    if threads is not None and 'DEGAP_GAP_BUDGET' in os.environ:
        env = os.environ.copy()
        del env['DEGAP_GAP_BUDGET']
        return {'env': env}
    return {}


def _extract_fasta_subset(source, destination, keep_ids):
    if not keep_ids:
        Path(destination).write_text("")
        return 0
    from DirectBridge import _extract_fasta_records

    records = _extract_fasta_records(source, keep_ids, check_duplicate_ids=keep_ids)
    with open(destination, "w") as dst:
        for name, (seq, _offset) in records.items():
            dst.write(f">{name}\n{seq}\n")
    return len(records)


def query_boundary(record, position, *, after=False):
    """Project an original query boundary through indels into the draft target."""
    q, t = record["qs"], record["ts"]
    found = []
    for op, tn, qn, _, _ in record["ops"]:
        if qn and q <= position <= q+qn:
            found.append(t + (position-q if op in ("=", "X") else 0))
        elif not qn and q == position:
            found.extend((t, t+tn))
        q += qn; t += tn
    if not found:
        raise ValueError("Original boundary is outside its alignment")
    return max(found) if after else min(found)


def target_boundary(record, position):
    q, t = record["qs"], record["ts"]
    for op, tn, qn, _, _ in record["ops"]:
        if tn and t <= position <= t+tn:
            return q + (position-t if op in ("=", "X") else 0)
        q += qn; t += tn
    raise ValueError("Overlap cut is outside the original flank alignment")


def original_edits(record):
    """Invert draft-target/original-query differences into proposed flank edits."""
    q = record["qs"]
    out = []
    for op, tn, qn, target, query in record["ops"]:
        if op != "=":
            out.append({"start0": q, "end0": q+qn, "original": query,
                        "proposed": target})
        q += qn
    return out


def normalize_edit(ref, start, end, original, proposed):
    """Left-normalize pure indels so homopolymer placement is not a new allele."""
    if not original and proposed:
        while start > 0 and ref[start-1].upper() == proposed[-1].upper():
            proposed = proposed[-1] + proposed[:-1]; start -= 1; end -= 1
    elif original and not proposed:
        while start > 0 and ref[start-1].upper() == original[-1].upper():
            original = original[-1] + original[:-1]; start -= 1; end -= 1
    return start, end, original.upper(), proposed.upper()


def read_edits(record, ref):
    t = record["ts"]
    out = set()
    for op, tn, _, target, query in record["ops"]:
        if op != "=":
            out.add(normalize_edit(ref, t, t+tn, target, query))
        t += tn
    return out


def projected_allele(record, ref, start, end):
    """Extract read sequence between outer target coordinates, in target orientation."""
    t = record["ts"]
    parts = []
    for op, tn, _, _, query in record["ops"]:
        if op == "I" and start <= t <= end:
            parts.append(query)
        elif op in ("=", "X") and t < end and t+tn > start:
            lo, hi = max(start, t), min(end, t+tn)
            parts.append(query[lo-t:hi-t] if query else ref[lo:hi].upper())
        t += tn
    return "".join(parts)


def unique_context_cut(context, read, max_edits):
    """Align context to the start of a read slice and return its unique best cut.

    Fix the outer start. Leave the inner end free, without scoring any proposed
    allele. Track equally good end coordinates, not equivalent paths to one end.
    """
    size = len(context)
    if not size:
        return None
    if read.startswith(context):  # The sole edit-distance-zero cut.
        return size
    # A prefix outside this length band costs more than max_edits by length alone.
    prefix = read[:size+max_edits]
    first = max(1, size-max_edits)
    if len(prefix) < first:
        return None
    row = list(range(len(prefix)+1))
    for i, base in enumerate(context, 1):
        next_row = [i]
        for j, other in enumerate(prefix, 1):
            next_row.append(min(next_row[-1]+1, row[j]+1, row[j-1]+(base != other)))
        row = next_row
    best = min(row[first:])
    if best > max_edits:
        return None
    cuts = [j for j in range(first, len(row)) if row[j] == best]
    return cuts[0] if len(cuts) == 1 else None


def terminal_projection_allele(record, ref, start, end, pad, max_edits):
    """Locate both cuts with their own contexts before examining the edit itself."""
    lo, hi = start-pad, end+pad
    if not record["ts"] <= lo < start < end < hi <= record["te"]:
        return None
    read = projected_allele(record, ref, lo, hi)
    left = unique_context_cut(ref[lo:start].upper(), read, max_edits)
    right = unique_context_cut(ref[end:hi].upper()[::-1], read[::-1], max_edits)
    if left is None or right is None or left+right > len(read):
        return None
    return read[left:len(read)-right]


def clip_at_boundary(record, side):
    return record["qlen"]-record["qe"] if side == "L" else record["qs"]


def _tip_span(old, draft_tip, policy):
    """Project from the fixed interior anchor towards the gap (both sides).

    Only move a cut for a small internal indel with a unique best endpoint
    and a matching terminal run. A free terminal insertion/deletion cannot
    be assigned to the flank rather than the gap. This proposes, never votes.
    """
    size = len(old)
    if not 0 < size <= 200:
        return size
    old, draft_tip = old.upper(), draft_tip.upper()
    if draft_tip.startswith(old):
        return size
    edits = min(policy["projection_max_context_edits"], size // 5)
    cut = unique_context_cut(old, draft_tip, edits)
    if cut and cut != size and draft_tip[:cut].endswith(old[-8:]):
        return cut
    return size


def _effective_repair_window(length, policy):
    """Shrink terminal repair window on short flanks while preserving >=1,000 bp core."""
    return min(policy["repair_window"], max(0, length - 1000))


def has_interior_anchor(record, side, length, policy):
    # Check aligned query coverage *inside* the protected core, not just the
    # total alignment span (which could mostly be within the repair window).
    window = _effective_repair_window(length, policy)
    start, end = (0, length - window) if side == "L" else (window, length)
    q = record["qs"]
    matched = 0
    for op, _, qn, _, _ in record["ops"]:
        if op == "=":
            matched += max(0, min(end, q+qn)-max(start, q))
        q += qn
    return matched >= policy["anchor"]


def read_support(ref, edits, records, *, side, left_length, gap_length, policy=POLICY):
    """One vote per distinct primary read, including non-proposed alleles."""
    unique = {}
    duplicates = set()
    for platform, record in records:
        key = (platform, record["name"])
        if not record["primary"] or record["mapq"] < policy["min_mapq"] or record["identity"] < .90:
            continue
        if key in unique:
            duplicates.add(key)
        unique[key] = record
    for key in duplicates:
        unique.pop(key, None)
    parsed = {}
    results = []
    offset = 0 if side == "L" else left_length + gap_length
    l_window = _effective_repair_window(left_length, policy)
    r_window = _effective_repair_window(max(0, len(ref) - left_length - gap_length), policy)
    for edit in edits:
        projected = edit.get("candidate_source") == "terminal_projection"
        key = normalize_edit(ref, edit["start0"]+offset, edit["end0"]+offset,
                             edit["original"], edit["proposed"])
        start, end = key[:2]
        alt, original, other = set(), set(), set()
        strands = set()
        unresolved = 0
        pad = min(policy["projection_padding"], policy["read_margin"]) if projected else 0
        for rid, record in unique.items():
            if record["ts"] > start-policy["read_margin"] or record["te"] < end+policy["read_margin"]:
                continue
            # Require an interior original anchor, not only reads of the draft extension.
            if side == "L" and record["ts"] > left_length - l_window - policy["anchor"]:
                continue
            if side == "R" and record["te"] < left_length + gap_length + r_window + policy["anchor"]:
                continue
            if projected:
                # ONT noise is tolerated only in the two locating contexts.
                # The intervening allele must still be exact; tied endpoints
                # remain conflicting votes, not abstentions.
                edits_allowed = policy["projection_max_context_edits"]
                if rid[0] == "ont":
                    edits_allowed = policy.get("projection_ont_max_context_edits", edits_allowed)
                allele = terminal_projection_allele(record, ref, start, end, pad, edits_allowed)
                if allele is None:
                    unresolved += 1
                    other.add(rid)
                elif allele == key[3]:
                    alt.add(rid); strands.add(record["strand"])
                elif allele == key[2]:
                    original.add(rid)
                else:
                    other.add(rid)
                continue
            if rid not in parsed:
                changes = read_edits(record, ref)
                # Hundreds of proposals can otherwise rescan every mismatch
                # of every long read for each vote. Intervals are inclusive:
                # starts <= end minus ends < start counts intersecting edits.
                index = (sorted(c[0] for c in changes), sorted(c[1] for c in changes)) if len(edits) >= 8 else None
                parsed[rid] = changes, index
            changes, index = parsed[rid]
            if key in changes:
                alt.add(rid); strands.add(record["strand"])
            elif (bisect_right(index[0], end) > bisect_left(index[1], start) if index is not None
                  else any(a <= end and b >= start for a, b, _, _ in changes)):
                other.add(rid)
            else:
                original.add(rid)
        total = len(alt)+len(original)+len(other)
        fraction = len(alt)/total if total else 0.0
        accepted = (len(alt) >= policy["min_support"] and fraction >= policy["min_fraction"]
                    and strands == {"+", "-"})
        results.append(dict(edit, side=side, status="accepted" if accepted else "retained",
                            reason=("read_confirmed_terminal_projection" if projected else "independent_spanning_reads")
                            if accepted else "insufficient_or_conflicting_read_support",
                            alt_reads=len(alt), ref_reads=len(original), other_reads=len(other),
                            spanning_reads=total, alt_fraction=fraction, strands=sorted(strands),
                            _alt_ids=alt))
        if projected:
            results[-1]["unresolved_context_reads"] = unresolved  # Subset of other_reads.
    selected = [item for item in results if item["status"] == "accepted"]
    if selected:
        shared = set.intersection(*(item["_alt_ids"] for item in selected))
        shared_strands = {unique[rid]["strand"] for rid in shared}
        if (len(shared) < policy["min_support"] or
                (any(item.get("candidate_source") == "terminal_projection" for item in selected)
                 and shared_strands != {"+", "-"})):
            for item in selected:
                item.update(status="retained", reason="inconsistent_read_support_across_end_edits")
    for item in results:
        item.pop("_alt_ids", None)
    return results



def consensus_proposals(ref, records, *, side, left_length, gap_length, policy=POLICY):
    """Discover end alleles even if the seed error survives in every assembly.

    Discovery is deliberately not an acceptance vote: read_support still requires
    spanning interior anchors, both strands, allele fraction and shared phase.
    Boundary-touching indels are excluded here because gap/flank attribution
    cannot be inferred from a read indel alone; substitutions retain coordinates.
    """
    offset = 0 if side == "L" else left_length+gap_length
    length = left_length if side == "L" else len(ref)-offset
    window = _effective_repair_window(length, policy)
    lo, hi = (length-window, length) if side == "L" else (offset, offset+window)
    alleles = {}
    for platform, record in records:
        if not record["primary"] or record["mapq"] < policy["min_mapq"] or record["identity"] < .90:
            continue
        for allele in read_edits(record, ref):
            start, end, original, proposed = allele
            if start < lo or end > hi:
                continue
            touches_gap = (side == "L" and end >= left_length) or (side == "R" and start <= offset)
            if touches_gap and len(original) != len(proposed):
                continue
            alleles.setdefault(allele,set()).add((platform,record["name"]))
    return [{"start0":a-offset,"end0":b-offset,"original":old,"proposed":new,
             "candidate_source":"read_consensus"}
            for (a,b,old,new),ids in sorted(alleles.items()) if len(ids)>=policy["min_support"]]


def load_plan(evidence):
    path = Path(evidence["plan_path"])
    if digest(path) != evidence["plan_sha256"]:
        raise ValueError("Junction composition receipt changed")
    plan = read_json(path)
    for piece in plan["pieces"]:
        if digest(piece["path"]) != piece["sha256"]:
            raise ValueError("Junction component changed")
        if not 0 <= piece["start"] < piece["end"] <= len(sequence(piece["path"])):
            raise ValueError("Junction component coordinates changed")
    return plan


def plan_sequence(plan):
    return "".join(sequence(p["path"])[p["start"]:p["end"]] for p in plan["pieces"])


def exact_seam_witnesses(ref, records, cut, *, excluded, probes=None, min_mapq=20):
    if min(cut, len(ref) - cut) < 500:
        return set()
    seen = set()
    bad = set()
    ok = set()
    for _, r in records:
        name = r["name"]
        if not r["primary"] or name in excluded:
            continue
        if name in seen:
            bad.add(name)
        seen.add(name)
        if r["mapq"] < min_mapq or r["identity"] < 0.92 or r["ts"] > cut - 500 or r["te"] < cut + 500:
            continue
        if probes is not None:
            observed = [
                i
                for i, w in probes
                if r["ts"] <= cut + i
                and r["te"] >= cut + i + 31
                and projected_allele(r, ref, cut + i, cut + i + 31) == w
            ]
            if len(observed) < 3 or max(observed) - min(observed) < 2000:
                continue
        # Large deletions can span both coordinates without observing either side.
        left = projected_allele(r, ref, cut - 500, cut)
        right = projected_allele(r, ref, cut, cut + 500)
        if (
            min(len(left), len(right)) >= 475
            and projected_allele(r, ref, cut - 31, cut + 31) == ref[cut - 31 : cut + 31]
        ):
            ok.add(name)
    return ok - bad


class BoundaryVerifier:
    def __init__(self, base, seeds, directory, *, policy=None):
        self.base = base
        self.assembly_reads = frozenset()
        self.baseline = getattr(base,"tandem_baseline",None)
        self.origins = {key: Version.capture(key, 0, path) for key, _, path in seeds}
        self.directory = Path(directory)
        self.policy = dict(POLICY, **(policy or {}))
        from FamilyTools import stat_fingerprint
        self.tool = shutil.which("minimap2")
        self.native_tool = self.tool
        self.tool_hash = stat_fingerprint(self.tool) if self.tool else None
        self.sources = []
        for platform in ("hifi", "ont"):
            path = (getattr(base, "reads_info", {}) or {}).get("working_"+platform)
            if path:
                cache = getattr(base, "_junction_source_hashes", {})
                if path not in cache:
                    cache[path] = stat_fingerprint(path)
                base._junction_source_hashes = cache
                self.sources.append((platform, str(Path(path).resolve()), cache[path]))

    WINDOW_SCREEN_THRESHOLD_BYTES = 4 * 1024 * 1024
    WINDOW_SCREEN_PAD_BP = 2000
    MAX_SCREEN_CANDIDATES = 2500

    def _tool_command(self):
        tool = self.tool
        if isinstance(tool, (list, tuple)):
            return [str(part) for part in tool]
        path = str(tool)
        if path.endswith(".py"):
            return [sys.executable, path]
        return [path]

    def _independent_witnesses(self, ids, records, maps):
        # Two normalized captures can name the same molecule, including a
        # molecule already used by either assembly. Retain one auditable ID.
        from DirectBridge import original_read_ids
        votes = {(p, r["name"]) for p, r in records if r["name"] in ids and r["primary"]}
        used = {(p, name) for p, (prefix, _) in maps.items() for name in self.assembly_reads
                if name.startswith(prefix + "_")}
        originals = original_read_ids(votes | used, maps, strict=False)
        if any(key not in originals for key in votes if key[0] in maps):
            raise ValueError("Selected seam witness reads absent from original ID map")
        if used and ({name for _, name in used} - {name for key, name in ((k, k[1]) for k in originals) if key in used}):
            raise ValueError("Selected assembly reads absent from original ID map")
        excluded = set(self.assembly_reads) | {originals[key] for key in used if key in originals}
        witnesses = {}
        for key in sorted(votes):
            original = originals.get(key, key[1])
            if original not in excluded:
                witnesses.setdefault(original, key[1])
        return set(witnesses.values())

    def _verify_tandem_seam(self, root, draft, cut, probes):
        path = root / "tandem-seam.fa"
        path.write_text(">draft\n" + draft + "\n")
        window = _seam_window(len(draft), cut, probes)
        rows = self._align_sources(root, "tandem-seam-", path, window=window)
        return exact_seam_witnesses(draft, rows, cut, excluded=self.assembly_reads, probes=probes)

    def _align_sources(self, root, prefix, reference, **intervals):
        from ResourceLeaseClient import cli_threads, round_threads
        count = len(self.sources)
        if not count:
            return []
        total = round_threads(cli_threads(getattr(self.base, 'thread', 1)))

        def align(source, threads):
            platform, reads, checksum = source
            rows = []
            self._align_window(root, prefix + platform, reference, reads, 'map-' + platform,
                               source_hash=checksum, records=rows, threads=threads, **intervals)
            return rows

        if count == 1 or total < 2 * count:
            return [row for source in self.sources for row in align(source, total)]
        share, extra = divmod(total, count)
        allocations = [share + (i < extra) for i in range(count)]
        with ThreadPoolExecutor(max_workers=count) as pool:
            # map preserves source order even when ONT finishes first.
            return [row for rows in pool.map(align, self.sources, allocations) for row in rows]

    def _align_window(self, root, name, reference, queries, preset, window=None, source_hash=None, *,
                      windows=None, records=None, threads=None):
        if (window is None) == (windows is None):
            raise ValueError("Specify exactly one of window or windows")
        windows = sorted(windows) if windows is not None else [window]
        if not windows:
            raise ValueError("Missing junction support windows")
        if any(lo > hi for lo, hi in windows):
            raise ValueError("Invalid junction support window")

        def consume(paf):
            # Validate before publication, handing the same decoded rows to
            # the caller. Cached PAFs go through exactly the same filters.
            staged = [
                (preset.removeprefix("map-"), row)
                for row in paf_records(paf, windows=windows, primary_only=True,
                                       min_mapq=min(20, self.policy["min_mapq"]), min_identity=.90,
                                       keep_filtered_primary=True)
            ]
            if records is not None:
                records.extend(staged)

        if Path(queries).stat().st_size <= self.WINDOW_SCREEN_THRESHOLD_BYTES:
            return self._align(root, name, reference, queries, preset, source_hash, consume=consume, threads=threads)
        if not self.tool:
            raise FileNotFoundError("minimap2 is required for checked junction boundaries")
        path, receipt = root/(name+".paf"), root/(name+".json")
        cpu = str(threads if threads is not None else getattr(self.base, "thread", 1))
        launch = _mapper_kwargs(threads)
        pad = self.WINDOW_SCREEN_PAD_BP
        merged = _merge_windows(windows, pad)
        # Only merge padded slices for coarse screening, never broaden the
        # exact evidence filter to include the unrequested space between them.
        ref_records = []
        with Path(reference).open("r", encoding="utf-8") as fh:
            hdr, buf = None, []
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    if hdr is not None:
                        ref_records.append((hdr, "".join(buf)))
                    hdr, buf = line[1:].split()[0], []
                else:
                    buf.append(line)
            if hdr is not None:
                ref_records.append((hdr, "".join(buf)))
        if len(merged) > 1 and len(ref_records) != 1:
            raise ValueError("Disjoint junction windows require one reference sequence")
        slices = []
        targets = None
        if len(ref_records) == 1:
            header, seq = ref_records[0]
            for i, (lo, hi) in enumerate(merged):
                target = header if len(merged) == 1 else f"w{i}"
                start = min(len(seq), max(0, lo - pad))
                end = max(start, min(len(seq), hi + pad))
                slices.append((target, start, end))
            if len(slices) > 1:
                targets = {key: (interval, start) for (key, start, _), interval in zip(slices, merged)}
        screen_ref = root/(name+".screen_ref.fa.pending")
        screen_target = screen_ref if slices else Path(reference)
        # Keep the existing short-hit screen. Coarse spans are approximate;
        # only exact full-reference hits can supply downstream evidence.
        min_screen_span = max(0, min(self.policy["anchor"] + self.policy["read_margin"], 700) - 50)
        tool_cmd = self._tool_command()
        screen_options = ["-x", preset, "-U", WING_MINIMIZER_BOUNDS, "--secondary=no"]
        screen_cmd = [*tool_cmd, *screen_options, "-t", cpu, str(screen_target), str(queries)]
        exact_flags = [*tool_cmd, "-x", preset, "-c", "--cs=long", "--secondary=no", "-t", cpu]
        from FamilyTools import stat_fingerprint
        current_source = stat_fingerprint(queries) if source_hash else digest(queries)
        if source_hash and current_source != source_hash:
            raise ValueError("Original reads changed during junction validation")
        # Runtime CPU grants are not mapping semantics or stable resume keys.
        identity = fingerprint(["window-v6", screen_options, digest(reference), current_source, self.tool_hash,
                                windows, merged, slices, pad, min_screen_span,
                                self.policy["min_mapq"], self.MAX_SCREEN_CANDIDATES])
        if receipt.exists():
            saved = read_json(receipt)
            if saved != {"identity": identity, "sha256": digest(path)}:
                raise ValueError("Completed junction alignment changed")
            consume(path)
            return path
        # Content-addressed locus cache shared across all (L_i, R_j) pairs for the same gap:
        # multiple version pairs often produce identical protected.fa and support windows,
        # avoiding O(R^2) redundant scans of the full read library.
        cache_dir = self.directory / "_window_cache"
        cache_writable = True
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            if exc.errno not in _CACHE_READONLY_ERRNOS:
                raise
            cache_writable = False
        shared_paf = cache_dir / (identity + ".paf")
        shared_receipt = cache_dir / (identity + ".json")
        # Pin a matching PAF/receipt generation across concurrent processes.
        # Never hold the cache lock during a mapper invocation.
        lock_path = cache_dir / (identity + ".lock")
        pending = path.with_suffix(".paf.pending")
        try:
            with _cache_lock(lock_path, fcntl.LOCK_SH):
                if shared_receipt.exists() and shared_paf.exists():
                    saved_shared = None
                    try:
                        candidate_receipt = read_json(shared_receipt)
                        _atomic_link_or_copy(shared_paf, pending)
                        if candidate_receipt == {"identity": identity, "sha256": digest(pending)}:
                            consume(pending)
                            saved_shared = candidate_receipt
                    except (OSError, ValueError):
                        pass
                    if saved_shared is not None:
                        try:
                            pending.replace(path)
                            atomic_json(receipt, saved_shared)
                            return path
                        finally:
                            pending.unlink(missing_ok=True)
                    pending.unlink(missing_ok=True)
        except OSError as exc:
            if exc.errno not in _CACHE_READONLY_ERRNOS:
                raise
        screen_err = root/(name+".screen.stderr.log")
        candidates = root/(name+".candidates.fa.pending")
        try:
            active_slices = [(key, lo, hi) for key, lo, hi in slices if hi > lo]
            if slices and not active_slices:
                keep_ids = set()
            else:
                if active_slices:
                    with screen_ref.open('w') as output:
                        for key, lo, hi in active_slices:
                            output.write(f">{key}\n{seq[lo:hi]}\n")
                with screen_err.open("wb") as errors, subprocess.Popen(
                    screen_cmd, stdout=subprocess.PIPE, stderr=errors, text=True, **launch
                ) as proc:
                    assert proc.stdout is not None
                    keep_ids = _screen_candidates(proc.stdout, merged[0], slices[0][1] if slices else 0,
                                                  min_screen_span, self.policy["min_mapq"], self.MAX_SCREEN_CANDIDATES,
                                                  pad, targets=targets)
                    rc = proc.wait()
                if rc != 0 or "[ERROR]" in screen_err.read_text(errors="replace"):
                    raise RuntimeError("minimap2 reported a junction alignment error")
            if not keep_ids:
                pending.write_text("")
            else:
                _extract_fasta_subset(queries, candidates, keep_ids)
                exact_cmd = exact_flags + [str(reference), str(candidates)]
                with pending.open("wb") as output, (root/(name+".stderr.log")).open("wb") as errors:
                    subprocess.run(exact_cmd, stdout=output, stderr=errors, check=True, **launch)
                if "[ERROR]" in (root/(name+".stderr.log")).read_text(errors="replace"):
                    raise RuntimeError("minimap2 reported a junction alignment error")
            consume(pending)
            pending.replace(path)
            paf_sha = digest(path)
            receipt_data = {"identity": identity, "sha256": paf_sha}
            atomic_json(receipt, receipt_data)
            if cache_writable:
                try:
                    with _cache_lock(lock_path, fcntl.LOCK_EX):
                        _atomic_link_or_copy(path, shared_paf)
                        atomic_json(shared_receipt, receipt_data)
                except OSError as exc:
                    if exc.errno not in _CACHE_READONLY_ERRNOS:
                        raise
            return path
        finally:
            pending.unlink(missing_ok=True)
            candidates.unlink(missing_ok=True)
            screen_ref.unlink(missing_ok=True)

    def _align(self, root, name, reference, queries, preset, source_hash=None, *, include_cs=True, consume=None,
               threads=None):
        if not self.tool:
            raise FileNotFoundError("minimap2 is required for checked junction boundaries")
        path, receipt = root/(name+".paf"), root/(name+".json")
        flags = ["-x", preset, "-c"]
        if include_cs:
            flags.append("--cs=long")
        flags.extend(["--secondary=no", "-t", str(getattr(self.base, "thread", 1)), str(reference), str(queries)])
        logical_tool = (
            self.native_tool
            if isinstance(self.tool, str) and self.tool.endswith(".py") and getattr(self, "native_tool", None)
            else self.tool
        )
        command = [logical_tool, *flags]
        if threads is not None:
            flags[flags.index('-t') + 1] = str(threads)
        exec_cmd = [*self._tool_command(), *flags]
        from FamilyTools import stat_fingerprint
        current_source = stat_fingerprint(queries) if source_hash else digest(queries)
        if source_hash and current_source != source_hash:
            raise ValueError("Original reads changed during junction validation")
        identity = fingerprint([command, digest(reference), current_source, self.tool_hash])
        if receipt.exists():
            saved = read_json(receipt)
            if saved != {"identity": identity, "sha256": digest(path)}:
                raise ValueError("Completed junction alignment changed")
            if consume is not None:
                consume(path)
            return path
        pending = path.with_suffix(".paf.pending")
        try:
            with pending.open("wb") as output, (root/(name+".stderr.log")).open("wb") as errors:
                subprocess.run(exec_cmd, stdout=output, stderr=errors, check=True, **_mapper_kwargs(threads))
            if "[ERROR]" in (root/(name+".stderr.log")).read_text(errors="replace"):
                raise RuntimeError("minimap2 reported a junction alignment error")
            # Validate before publishing a completion receipt. Empty PAF is valid absence of evidence.
            if consume is not None:
                consume(pending)
            else:
                for _ in paf_records(pending, require_cs=include_cs):
                    pass
            pending.replace(path)
            atomic_json(receipt, {"identity": identity, "sha256": digest(path)})
            return path
        finally:
            pending.unlink(missing_ok=True)

    def __call__(self, candidate, left, right, comparison_directory):
        from FamilyOverlap import joined_sequence
        a, b = self.origins[left.family], self.origins[right.family]
        a.verify(); b.verify()
        evidence = candidate.evidence or {}
        requires_seam = bool(evidence.get("requires_seam_read_support"))
        # The new rescue paths require continuous, independent evidence on
        # the delivered sequence, not just PAF endpoints straddling the cut.
        rescue = requires_seam and candidate.overlap >= 5000 and not evidence.get("tandem_cuts")
        bindings = {}
        if rescue:
            from DirectBridge import normalized_read_maps
            from FamilyTools import full_stat_fingerprint
            maps = normalized_read_maps(self.base)
            bindings = {p: (prefix, full_stat_fingerprint(path)) for p, (prefix, path) in maps.items()}
        identity = fingerprint(["junction-v7", self.MAX_SCREEN_CANDIDATES, WING_MINIMIZER_BOUNDS,
                                self.WINDOW_SCREEN_THRESHOLD_BYTES, self.WINDOW_SCREEN_PAD_BP,
                                candidate.__dict__, left.__dict__, right.__dict__, a.__dict__, b.__dict__, self.policy,
                                self.sources, self.tool_hash, sorted(self.assembly_reads), bindings])
        root = self.directory/identity
        root.mkdir(parents=True, exist_ok=True)
        plan_path = root/"composition.json"
        plan_receipt = root/"composition.receipt.json"
        if plan_receipt.exists():
            receipt = read_json(plan_receipt)
            if receipt.get("identity") != identity or receipt.get("sha256") != digest(plan_path):
                raise ValueError("Completed junction composition changed")
            evidence = dict(candidate.evidence or {}, plan_path=str(plan_path.resolve()), plan_sha256=receipt["sha256"])
            load_plan(evidence)
            return replace(candidate, evidence=evidence), "eligible_connection"
        draft = joined_sequence(candidate, left, right)
        target = root/"draft.fa"
        target.write_text(">draft\n"+draft+"\n")
        queries = root/"originals.fa"
        original = {"L": sequence(a.path), "R": sequence(b.path)}
        queries.write_text(">L\n"+original["L"]+"\n>R\n"+original["R"]+"\n")
        mapped = []
        self._align(root, "boundaries", target, queries, "asm20", consume=lambda path: mapped.extend(paf_records(path)))
        anchors = {}
        for side in ("L", "R"):
            length = len(original[side])
            window = _effective_repair_window(length, self.policy)
            hits = [r for r in mapped if r["name"] == side and r["primary"] and r["strand"] == "+"
                    and r["qlen"] == length and r["tlen"] == len(draft)
                    and r["mapq"] >= self.policy["min_mapq"]
                    and r["identity"]*100 >= self.policy["min_boundary_identity"]
                    and r["qe"]-r["qs"] >= min(1000, length)
                    and (clip_at_boundary(r, side) == 0 or
                         (clip_at_boundary(r, side) <= window and has_interior_anchor(r, side, length, self.policy)))]
            if len(hits) != 1:
                return None, "ambiguous_or_unmapped_original_"+side+"_boundary"
            anchors[side] = hits[0]
        left_clip, right_clip = (clip_at_boundary(anchors[side], side) for side in ("L", "R"))
        left_end, right_start = anchors["L"]["te"], anchors["R"]["ts"]
        left_cut = left_end + left_clip if left_clip else query_boundary(anchors["L"], len(original["L"]), after=True)
        right_cut = right_start - right_clip if right_clip else query_boundary(anchors["R"], 0)
        projected = {}
        clipped = left_clip or right_clip
        if clipped and left_end <= right_start:
            # Project only into the space between the two aligned interiors.
            # If extrapolation alone crosses the cuts it is NOT overlap proof.
            extra = self.policy["projection_max_context_edits"]
            if left_clip:
                tip = draft[left_end:min(right_start, left_cut+extra)]
                left_cut = left_end + _tip_span(original["L"][-left_clip:], tip, self.policy)
            if right_clip:
                tip = draft[max(left_end, right_cut-extra):right_start]
                right_cut = right_start - _tip_span(original["R"][:right_clip][::-1], tip[::-1], self.policy)
            if not 0 <= left_cut <= right_cut <= len(draft):
                return None, "unresolved_clipped_original_boundaries"
            for side, clip, start, end, proposed in (
                    ("L", left_clip, len(original["L"])-left_clip, len(original["L"]), draft[left_end:left_cut]),
                    ("R", right_clip, 0, right_clip, draft[right_cut:right_start])):
                if clip:
                    old = original[side][start:end].upper()
                    if old == proposed.upper():
                        # Repetition alone cannot establish which copy defined the cut.
                        # Preserve the original only if both flanking contexts locate
                        # this exact sequence once in the mapped neighbourhood.
                        key = draft[
                            max(0, (left_cut - left_clip if side == "L" else right_cut) - 31) : (
                                left_cut if side == "L" else right_cut + right_clip
                            )
                            + 31
                        ]
                        if len(key) == clip + 62 and draft.count(key) == 1:
                            projected[side] = {
                                "preserve": True,
                                "start0": start,
                                "end0": end,
                                "original": old,
                                "proposed": old,
                            }
                            continue
                        return None, "ambiguous_original_preserving_cut"
                    if not re.fullmatch(r"[ACGT]+", proposed, re.IGNORECASE):
                        return None, "unresolved_clipped_original_"+side+"_boundary"
                    projected[side] = {"start0": start, "end0": end, "original": old,
                                       "proposed": proposed.upper(), "candidate_source": "terminal_projection"}
        summary = {"mode": "gap", "gap_length": max(0, right_cut-left_cut),
                   "flank_length_delta": 0, "overlap_trim": 0,
                   "policy": self.policy, "flanks": {}, "repairs": [], "warnings": []}
        preserve={s:projected.pop(s) for s in list(projected) if projected[s].get('preserve')}
        if projected:
            summary["warnings"].append("Soft-clipped original tail projected; accepted only with independent spanning reads")
        pieces = []
        def origin_piece(side, start, end):
            if end > start:
                v = a if side == "L" else b
                pieces.append({"kind": "original", "family": v.family, "path": v.path,
                               "sha256": v.sha256, "start": start, "end": end})
        def new_piece(text, kind):
            if text:
                path = root/(f"part-{len(pieces)}-{kind}.fa")
                path.write_text(f">{kind}\n{text}\n")
                pieces.append({"kind": kind, "path": str(path.resolve()), "sha256": digest(path),
                               "start": 0, "end": len(text)})
        if left_cut > right_cut:
            # Shared aligned target span, possibly with clipped originals.
            # Never patch either tip here: project into the R alignment and
            # prove the entire trim against the two *original* sequences.
            if clipped and not 0 <= right_cut < left_cut <= len(draft):
                return None, "unresolved_clipped_original_boundaries"
            try:
                trim = target_boundary(anchors["R"], left_cut)
                left_overlap = len(original["L"]) - target_boundary(anchors["L"], right_cut)
            except ValueError:
                return None, "unresolved_original_overlap_cut"
            if not (0 < trim < len(original["R"]) and 0 < left_overlap <= len(original["L"])):
                return None, "unresolved_original_overlap_cut"
            if (candidate.evidence or {}).get("tandem_cuts"):
                return None,"tandem_overhang_not_original_overlap_dedup"
            from DirectBridge import verified_original_overlap
            if not verified_original_overlap(original["L"], original["R"], trim, left_overlap=left_overlap):
                return None, "unproven_original_overlap"
            if getattr(self.base, "internal_islands", False):
                return None, "overlap_cannot_preserve_internal_island"
            if rescue:
                seam_pos = len(original["L"])
                protected = None  # No gap-mode support alignment to reuse.
            elif requires_seam:
                if not self.sources:
                    return None, "insufficient_spanning_reads_for_medium_overlap"
                seam_draft = original["L"] + original["R"][trim:]
                seam = len(original["L"])
                win_lo, win_hi = max(0, seam - 15000), min(len(seam_draft), seam + 15000)
                seam_rel = seam - win_lo
                if seam_rel < 500 or (win_hi - win_lo) - seam_rel < 500:
                    return None, "insufficient_spanning_reads_for_medium_overlap"
                seam_ref = root / "seam_overlap.fa"
                seam_ref.write_text(">seam\n" + seam_draft[win_lo:win_hi] + "\n")
                # This -c alignment supplies the final MAPQ/identity vote;
                # unlike a coarse screen there is no exact second pass.
                seam_hits = set()
                for platform, path, checksum in self.sources:
                    if len(seam_hits) >= 2:
                        break
                    paf = self._align(root, "seam-" + platform, seam_ref, path,
                                      "map-hifi" if platform == "hifi" else "map-ont", checksum,
                                      include_cs=False)
                    for r in paf_records(paf, require_cs=False):
                        if (r["primary"] and r["mapq"] >= self.policy["min_mapq"]
                                and r["identity"] >= 0.92
                                and r["ts"] <= seam_rel - 500 and r["te"] >= seam_rel + 500):
                            seam_hits.add((platform, r["name"]))
                            if len(seam_hits) >= 2:
                                break
                if len(seam_hits) < 2:
                    return None, "insufficient_spanning_reads_for_medium_overlap"
            summary.update(mode="overlap", gap_length=-trim, overlap_trim=trim, left_overlap=left_overlap)
            summary["warnings"].append("Original overlap deduplicated; left original copy retained, not polished")
            origin_piece("L", 0, len(original["L"])); origin_piece("R", trim, len(original["R"]))
            for side in ("L", "R"):
                summary["flanks"][side] = {"status": "preserved", "proposed_variants": 0,
                                            "accepted_variants": 0, "protected_variants": 0}
        else:
            gap = draft[left_cut:right_cut]
            protected = original["L"]+gap+original["R"]
            proposals = {}
            for side in ("L", "R"):
                proposed = original_edits(anchors[side])
                window = _effective_repair_window(len(original[side]), self.policy)
                proposals[side] = []
                for edit in proposed:
                    # A normalized event must also remain inside its permitted end.
                    norm = normalize_edit(original[side], edit["start0"], edit["end0"], edit["original"], edit["proposed"])
                    edit = dict(edit, start0=norm[0], end0=norm[1], original=norm[2], proposed=norm[3], candidate_source="assembly")
                    inside = (edit["start0"] >= len(original[side])-window if side == "L" else edit["end0"] <= window)
                    if inside and window:
                        proposals[side].append(edit)
                    else:
                        summary["repairs"].append(dict(edit, side=side, status="protected", reason="outside_bounded_terminal_window"))
            support_records = []
            tcuts = (candidate.evidence or {}).get("tandem_cuts") or ()
            left_pos = len(original["L"])
            right_pos = left_pos + len(gap)
            if requires_seam and not tcuts:
                # A medium-overlap join can be deep inside the recovered gap.
                seam_pos = min(max(left_pos, left_pos + candidate.left_end - left_cut), right_pos)
                if rescue:
                    # A join inside a restored original is not the gap boundary.
                    # Map it through that flank's cs path instead of clamping.
                    try:
                        if candidate.left_end < left_cut:
                            seam_pos = target_boundary(anchors["L"], candidate.left_end)
                        elif candidate.left_end > right_cut:
                            seam_pos = right_pos + target_boundary(anchors["R"], candidate.left_end)
                    except ValueError:
                        return None, "unresolved_overlap_seam"
            if self.sources and (requires_seam or tcuts or preserve or projected or any(
                    len(original[side]) >= 1000 + self.policy["anchor"] for side in ("L", "R"))):
                reference = root/"protected.fa"
                reference.write_text(">protected\n"+protected+"\n")
                margin = self.policy["repair_window"] + self.policy["anchor"] + 5000
                windows = [(max(0, pos - margin), min(len(protected), pos + margin))
                           for pos in (left_pos, right_pos)]
                if tcuts:
                    probes = (candidate.evidence or {}).get("seam_probes")
                    projected_cut = left_pos + tcuts[0] - left_cut
                    if 0 <= projected_cut <= len(protected):
                        windows.append(_seam_window(len(protected), projected_cut, probes))
                    # When the context is in a restored flank, indels can
                    # shift the actual witness position away from projection.
                    context = draft[max(0, tcuts[0] - 500):tcuts[0] + 500]
                    if len(context) == 1000 and not (projected_cut >= 500 and
                            protected.startswith(context, projected_cut - 500)):
                        start = protected.find(context)
                        if start >= 0 and protected.find(context, start + 1) < 0:
                            windows.append(_seam_window(len(protected), start + 500, probes))
                elif requires_seam:
                    windows.append(_seam_window(len(protected), seam_pos))
                support_records = self._align_sources(root, "support-", reference, windows=windows)
            if preserve or projected or tcuts:
                support_records = [
                    (p, r) for p, r in support_records if r["name"] not in self.assembly_reads
                ]
            for side, edit in list(projected.items()):
                # Vote on retaining the old small repeat tip before proposing to
                # change it. Ambiguous/other alleles remain in the denominator.
                from TandemTail import terminal

                if (
                    len(edit["original"]) > self.policy["read_margin"]
                    or len(edit["original"]) != len(edit["proposed"])
                    or not terminal(original[side], "R" if side == "L" else "L")["period"]
                ):
                    continue
                tally = read_support(
                    protected,
                    [edit],
                    support_records,
                    side=side,
                    left_length=len(original["L"]),
                    gap_length=len(gap),
                    policy=self.policy,
                )[0]
                if (
                    tally["ref_reads"] >= self.policy["min_support"]
                    and tally["ref_reads"] >= self.policy["min_fraction"] * tally["spanning_reads"]
                ):
                    preserve[side] = projected.pop(side)
            for side, edit in preserve.items():
                pos = len(original["L"]) if side == "L" else len(original["L"]) + len(gap)
                context = protected[max(0, pos - 31) : pos + 31]
                if (
                    len(context) != 62
                    or protected.find(context, protected.find(context) + 1) >= 0
                    or len(
                        exact_seam_witnesses(protected, support_records, pos, excluded=self.assembly_reads)
                    )
                    < 2
                ):
                    return None, "insufficient_original_preserving_seam_support"
                proposals[side] = []
            if requires_seam and not tcuts and not rescue:
                # Legacy short overlaps use primary spanning reads.
                seam_reads = {
                    (plat, r["name"])
                    for plat, r in support_records
                    if r["primary"] and r["mapq"] >= self.policy["min_mapq"] and r["identity"] >= 0.92
                    and r["ts"] <= seam_pos - 500 and r["te"] >= seam_pos + 500
                }
                if len(seam_reads) < 2:
                    return None, "insufficient_spanning_reads_for_medium_overlap"
            for side in ("L", "R"):
                projection = projected.get(side)
                discovered = consensus_proposals(protected, support_records, side=side,
                                                 left_length=len(original["L"]), gap_length=len(gap), policy=self.policy)
                if side in preserve: discovered=[]
                merged = {(e["start0"],e["end0"],e["original"],e["proposed"]):e for e in proposals[side]}
                for edit in discovered:
                    key = (edit["start0"],edit["end0"],edit["original"],edit["proposed"])
                    if key in merged:
                        merged[key]["candidate_source"] = "assembly_and_reads"
                    else:
                        merged[key] = edit
                if projection:
                    # Protect the exact context used to vote on the projected
                    # haplotype. A normalized equivalent indel can land just
                    # outside the clipped interval; applying both duplicates it.
                    start, end = projection["start0"], projection["end0"]
                    pad = min(self.policy["projection_padding"], self.policy["read_margin"])
                    merged = {key: edit for key, edit in merged.items()
                              if edit["end0"] < start-pad or edit["start0"] > end+pad}
                    merged[(start,end,projection["original"],projection["proposed"])] = projection
                proposals[side] = sorted(merged.values(), key=lambda e:(e["start0"],e["end0"],e["proposed"]))
                summary["repairs"].extend(read_support(protected, proposals[side], support_records, side=side,
                                                       left_length=len(original["L"]), gap_length=len(gap), policy=self.policy))
                events = [r for r in summary["repairs"] if r["side"] == side]
                accepted = sorted((r for r in events if r["status"] == "accepted"), key=lambda r:(r["start0"],r["end0"]))
                # Conflicting/overlapping proposed changes are not a composable correction.
                if any(y["start0"] < x["end0"] for x,y in zip(accepted, accepted[1:])):
                    for item in accepted:
                        item.update(status="retained", reason="overlapping_proposed_edits")
                    accepted = []
                if projection and not any(e.get("candidate_source") == "terminal_projection" for e in accepted):
                    atomic_json(root/"terminal-projection-rejected.json", {
                        "policy": self.policy, "repairs": [e for e in events
                            if e.get("candidate_source") == "terminal_projection"]})
                    return None, "insufficient_read_support_for_clipped_original_"+side+"_boundary"
                cursor = 0
                for edit in accepted:
                    if original[side][edit["start0"]:edit["end0"]].upper() != edit["original"]:
                        raise ValueError("Proposed repair does not match its original flank")
                    origin_piece(side, cursor, edit["start0"])
                    new_piece(edit["proposed"], "repair")
                    cursor = edit["end0"]
                    summary["flank_length_delta"] += len(edit["proposed"])-len(edit["original"])
                origin_piece(side, cursor, len(original[side]))
                if side == "L":
                    new_piece(gap, "gap")
                summary["flanks"][side] = {
                    "status": "repaired" if accepted else ("conflict" if proposals[side] else "preserved"),
                    "proposed_variants": len(events), "accepted_variants": len(accepted),
                    "protected_variants": sum(r["status"] == "protected" for r in events)}
            if any(r["status"] == "retained" for r in summary["repairs"]):
                summary["warnings"].append("Unconfirmed end differences retained as original sequence; not proven corrections")
        accepted = [r for r in summary["repairs"] if r["status"] == "accepted"]
        summary["left_replace_bases"] = max([len(original["L"])-r["start0"] for r in accepted if r["side"] == "L"] or [0])
        summary["right_replace_bases"] = (summary["overlap_trim"] if summary["mode"] == "overlap" else
            max([r["end0"] for r in accepted if r["side"] == "R"] or [0]))
        plan = {"schema": 1, "identity": identity, "summary": summary, "pieces": pieces,
                "originals": {"L": a.__dict__, "R": b.__dict__}}
        if summary["mode"] == "gap" and getattr(self.base, "internal_islands", False):
            islands = getattr(self.base, "internal_island_seqs", None)
            if islands is None and self.baseline and getattr(self.base, "chromosome", None) and getattr(self.base, "gap_span0", None):
                from DirectBridge import extract_baseline_internal_islands
                islands = extract_baseline_internal_islands(
                    self.baseline, self.base.chromosome, self.base.gap_span0
                )
                self.base.internal_island_seqs = islands
            if islands:
                from DirectBridge import islands_uniquely_retained_in_order
                delivered_gap = plan_sequence(plan)
                left_keep = len(original["L"]) - summary["left_replace_bases"]
                right_keep = len(original["R"]) - summary["right_replace_bases"]
                integration_slice = delivered_gap[left_keep : len(delivered_gap) - right_keep]
                if not islands_uniquely_retained_in_order(integration_slice, islands):
                    return None, "merged_gap_does_not_preserve_internal_islands"
        if rescue:
            delivered = plan_sequence(plan)
            cut = seam_pos
            for edit in accepted:
                offset = 0 if edit["side"] == "L" else len(original["L"]) + summary["gap_length"]
                if offset + edit["start0"] < seam_pos:
                    if offset + edit["end0"] > seam_pos:
                        return None, "unresolved_overlap_seam"
                    cut += len(edit["proposed"]) - len(edit["original"])
            if delivered != protected:
                reference = root / "delivered-seam.fa"
                reference.write_text(">delivered\n" + delivered + "\n")
                support_records = self._align_sources(root, "delivered-seam-", reference,
                                                      window=_seam_window(len(delivered), cut))
            ids = exact_seam_witnesses(delivered, support_records, cut, excluded=self.assembly_reads,
                                       min_mapq=self.policy["min_mapq"])
            if len(ids) >= 2 and maps:
                ids = self._independent_witnesses(ids, support_records, maps)
            if len(ids) < 2:
                return None, "insufficient_spanning_reads_for_medium_overlap"
            summary["overlap_seam"] = {"cut": cut, "reads": sorted(ids)}
        if (candidate.evidence or {}).get("tandem_cuts"):
            # Verify the delivered allele, not a clamped gap coordinate or an
            # intermediate draft that did not retain the original flanks.
            delivered = plan_sequence(plan)
            cut = candidate.evidence["tandem_cuts"][0]
            context = draft[max(0, cut - 500) : cut + 500]
            if len(context) != 1000:
                return None, "short_tandem_seam_context"
            pos = delivered.find(context)
            if pos < 0 or delivered.find(context, pos + 1) >= 0:
                return None, "ambiguous_delivered_tandem_seam"
            pos += 500
            probes = candidate.evidence["seam_probes"]
            ids = (
                exact_seam_witnesses(
                    delivered, support_records, pos, excluded=self.assembly_reads, probes=probes
                )
                if delivered == protected
                else self._verify_tandem_seam(root, delivered, pos, probes)
            )
            if len(ids) < 2:
                return None, "insufficient_independent_tandem_seam_support"
            summary['tandem_seam']={'cut':pos,'reads':sorted(ids),'placement':candidate.evidence['certificates']}
        atomic_json(plan_path, plan)
        atomic_json(plan_receipt, {"identity": identity, "sha256": digest(plan_path)})
        evidence = dict(candidate.evidence or {}, plan_path=str(plan_path.resolve()), plan_sha256=digest(plan_path))
        return replace(candidate, evidence=evidence), "eligible_connection"
