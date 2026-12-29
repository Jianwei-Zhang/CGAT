"""Checked MUMmer overlap adapter for immutable extension-family versions."""
import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
from dataclasses import replace

from ExtensionFamilies import Connection, atomic_json, fingerprint, read_json


NUCMER_MIN_MATCH = 40


def _possible_forward_seed(a, b):
    """One-sided rejection proof for nucmer -l, not a similarity threshold.

    Every forward 40-base exact match contains a 25-mer starting on the
    16-base grid in a. Probe ALL phases in b. A hit is inconclusive; so are
    ambiguous alphabets and inputs beyond the temporary set's memory bound.
    Reverse-only matches cannot supply any accepted block (including tandem).
    """
    if max(len(a), len(b)) > 2_000_000:
        return True
    a, b = sorted((a.upper(), b.upper()), key=len, reverse=True)
    if a.strip('ACGT') or b.strip('ACGT'):
        return True
    stride = 16
    k = NUCMER_MIN_MATCH - stride + 1
    words = {a[i:i+k] for i in range(0, len(a)-k+1, stride)}
    return any(b[i:i+k] in words for i in range(len(b)-k+1))


def _stat_fp(path):
    st = os.stat(path)
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_sequence(path):
    """Read one full sequence; input identities are validated by FamilySearch."""
    sequence = []
    headers = 0
    with open(path) as stream:
        for line in stream:
            text = line.strip()
            if not text:
                continue
            if text.startswith(">"):
                headers += 1
            elif headers != 1 or any(c.isspace() for c in text):
                raise ValueError(f"Invalid single-record FASTA: {path}")
            else:
                sequence.append(text)
    if headers != 1 or not sequence:
        raise ValueError(f"Expected one nonempty FASTA record: {path}")
    return "".join(sequence)


def parse_coords(path, left, right, *, left_offset, left_tail_length,
                 right_tail_length, edge, min_overlap=10000, allow_containment=False, diagnostics=None,
                 block_sink=None, allow_read_rescue=False):
    """Reference is right prefix; query is left suffix, as in old linkgap.

    Reject inverted overlaps. Return full sequence, zero-based half-open
    coordinates. The old initial direct check required identity >=80%; later
    linkgap did not impose that extra threshold. Keep that distinction explicit.
    """
    matches = []
    blocks = []
    stats = diagnostics if diagnostics is not None else {}
    stats.update(blocks=0, short=0, nonterminal=0, inverted=0)
    initial = left.number == right.number == 0
    with open(path) as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            fields = line.rstrip().split("\t")
            try:
                if len(fields) != 13:
                    raise ValueError("expected show-coords -TrHcl fields")
                a, b, c, d, ref_span, qry_span = map(int, fields[:6])
                identity = float(fields[6])
                ref_length, qry_length = map(int, fields[7:9])
                if (ref_length != right_tail_length or qry_length != left_tail_length or
                        fields[11:] != ["right", "left"] or
                        not math.isfinite(identity) or not 0 <= identity <= 100 or
                        not all(1 <= n <= ref_length for n in (a, b)) or
                        not all(1 <= n <= qry_length for n in (c, d)) or
                        ref_span != abs(b - a) + 1 or qry_span != abs(d - c) + 1):
                    raise ValueError("inconsistent coordinates or sequence identities")
            except (ValueError, IndexError) as error:
                raise ValueError(f"Invalid MUMmer coordinates at {path}:{line_number}: {error}") from error
            stats["blocks"] += 1
            if a > b or c > d:
                stats["inverted"] += 1
                if block_sink is not None:
                    block_sink.append({
                        "left_start": min(c, d) - 1 + left_offset,
                        "left_end": max(c, d) + left_offset,
                        "right_start": min(a, b) - 1,
                        "right_end": max(a, b),
                        "identity": round(identity, 2),
                        "strand": "-",
                    })
                continue
            if block_sink is not None:
                block_sink.append({
                    "left_start": c - 1 + left_offset,
                    "left_end": d + left_offset,
                    "right_start": a - 1,
                    "right_end": b,
                    "identity": round(identity, 2),
                    "strand": "+",
                })
            if initial and identity < 80:
                continue
            blocks.append((c - 1 + left_offset, d + left_offset, a - 1, b, identity))
            left_start, left_end = c - 1 + left_offset, d + left_offset
            right_start, right_end = a - 1, b
            # Old direct connection used zero-based endpoint distance; linkgap
            # used one-based reference start <= edge. Do not silently relax it.
            allowed_right_start = edge if initial else edge - 1
            terminal = left.length-left_end <= edge and right_start <= allowed_right_start
            contained = allow_containment and (
                (left_start <= edge and left.length-left_end <= edge) or
                (right_start <= edge and right.length-right_end <= edge))
            span = min(ref_span, qry_span)
            evidence = {"alignment_type": "containment"} if contained and not terminal else None
            if ref_span < min_overlap:
                if not (allow_read_rescue and terminal and 5000 <= span < 10000 and identity >= 98.5):
                    stats["short"] += 1
                    continue
                evidence = {"alignment_type": "medium_overlap", "requires_seam_read_support": True}
            elif not terminal and not contained:
                overhang = max(left.length - left_end, right_start)
                if not (allow_read_rescue and span >= 15000 and identity >= 98.5
                        and overhang <= 3000):
                    stats["nonterminal"] += 1
                    continue
                evidence = {"alignment_type": "near_terminal_overlap", "requires_seam_read_support": True}
            matches.append(Connection(
                left.family, left.number, right.family, right.number,
                identity, ref_span, left.length - left_end + right_start,
                left_start, left_end, right_start, right_end, evidence))
    # Chains must be monotone and nonoverlapping in BOTH sequences. Missing
    # intervals never count as aligned support. Bound small interruptions instead
    # of joining arbitrary repeat blocks into an invented bridge.
    blocks.sort()
    chains = []
    for index, block in enumerate(blocks):
        ls, le, rs, re, ident = block
        weight = min(le - ls, re - rs)
        options = [([block], weight, ident * weight)]
        for chain, covered, score in chains:
            prev = chain[-1]
            lg, rg = ls - prev[1], rs - prev[3]
            if (0 <= lg <= edge and 0 <= rg <= edge and
                    abs(lg - rg) <= max(20, int(0.05 * max(lg, rg)))):
                options.append((chain + [block], covered + weight, score + ident * weight))
        # Keep the best path ending here; do not enumerate exponentially many chains.
        best = max(options, key=lambda item: (item[1], item[2] / item[1]))
        chains.append(best)
        chain, covered, score = best
        medium = covered < min_overlap
        if len(chain) < 2 or (medium and not (
                allow_read_rescue and 5000 <= covered < 10000 and score / covered >= 98.5)):
            continue
        first, last = chain[0], chain[-1]
        allowed = edge if initial else edge - 1
        if left.length - last[1] > edge or first[2] > allowed:
            continue
        matches.append(Connection(left.family, left.number, right.family, right.number,
                                  score / covered, covered, left.length - last[1] + first[2],
                                  first[0], last[1], first[2], last[3],
                                  {"alignment_type": "collinear_chain", "blocks": len(chain),
                                   **({"requires_seam_read_support": True} if medium else {}),
                                   "unresolved_bases": sum(max(b[0]-a[1], b[2]-a[3])
                                                           for a, b in zip(chain, chain[1:])),
                                   "chain_blocks": [
                                       {"left_start": blk[0], "left_end": blk[1],
                                        "right_start": blk[2], "right_end": blk[3],
                                        "identity": round(blk[4], 2)}
                                       for blk in chain
                                   ]}))
    return matches


def tandem_dovetail(left_seq, right_seq, block, edge, baseline, *, offset=0, initial=False):
    from TandemTail import CAP, mapped_tip, genomic_unique, placed

    ls, le = block["left_start"] - offset, block["left_end"] - offset
    rs, re = block["right_start"], block["right_end"]
    if (
        block["strand"] != "+"
        or block["identity"] < 97
        or min(le - ls, re - rs) < 10000
        or ls <= 0
        or re >= len(right_seq)
        or not baseline
    ):
        return None
    lclip, rclip = len(left_seq) - le, rs
    if max(lclip, rclip) > CAP:
        return None
    verified = {}
    for side, need in [("L", lclip > edge), ("R", rclip > (edge if initial else edge - 1))]:
        if not need:
            continue
        if side == "L":
            cert = mapped_tip(left_seq, right_seq, (ls, le, rs, re), "R")
        else:
            cert = mapped_tip(right_seq, left_seq, (rs, re, ls, le), "L")
        if not cert:
            return None
        verified[side] = cert
    if not verified:
        return None
    unique = genomic_unique(baseline, {w for c in verified.values() for _, w in c["probes"]})
    if not all(placed(c["probes"], unique) for c in verified.values()):
        return None
    for c in verified.values():
        c["unique_probes"] = [w for _, w in c["probes"] if w in unique]
    if "R" in verified:
        lc, rc = verified["R"]["query_cut"], verified["R"]["ref_cut"]
    else:
        lc, rc = verified["L"]["ref_cut"], verified["L"]["query_cut"]
    cert = verified.get("R") or verified["L"]
    probes = [
        (cert["core"][0] + i - cert["ref_cut"], w) for i, w in cert["probes"] if w in cert["unique_probes"]
    ]
    return dict(
        alignment_type="tandem_overhang",
        tandem_cuts=[offset + lc, rc],
        certificates=verified,
        seam_probes=probes,
        requires_seam_read_support=True,
    )


class MummerOverlap:
    """Cache seed-end extraction and completed tool stages, not mutable histories."""

    def __init__(self, directory, edge, *, tools=None):
        if type(edge) is not int or edge < 0:
            raise ValueError("edge must be a nonnegative integer")
        self.directory = Path(directory)
        self.edge = edge
        self.tail_length = edge + 20000
        self.tools = {}
        for name in ("nucmer", "delta-filter", "show-coords"):
            executable = (tools or {}).get(name) or shutil.which(name)
            if not executable:
                raise FileNotFoundError(f"Required overlap tool is unavailable: {name}")
            self.tools[name] = str(Path(executable).resolve())
        self.contract = {
            "adapter": "family-mummer-v4-read-rescue", "chaining": "bounded-collinear-v1", "fallback": "full-forward-seed-v1", "edge": edge, "min_overlap": 10000,
            "min_match": NUCMER_MIN_MATCH,
            "tail_length": self.tail_length,
            "tools": {name: {"path": path, "sha256": _stat_fp(path)}
                      for name, path in self.tools.items()},
        }
        self.ends = {}
        self.validator = None
        self.diagnostics = {}

    def _end(self, version, side):
        key = (version, side)
        stat = os.stat(version.path)
        stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if key in self.ends and self.ends[key][0] == stamp:
            return self.ends[key][1:]
        # One verification/extraction per immutable version, not per opposite
        # historical version. Keep only the small tail in memory.
        version.verify()
        sequence = read_sequence(version.path)
        if len(sequence) != version.length:
            raise ValueError("FASTA length changed while extracting its endpoint")
        tail = sequence[-self.tail_length:] if side == "left" else sequence[:self.tail_length]
        offset = version.length - len(tail) if side == "left" else 0
        self.ends[key] = (stamp, tail, offset)
        return tail, offset

    def _stage(self, directory, name, command, inputs, output, *, generated=None):
        from FamilyTools import content_hash, fast_file_fingerprint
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
        with (directory / (name + ".stderr.log")).open("wb") as errors:
            if generated is not None:
                subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=errors)
                if not generated.is_file() or generated.stat().st_size == 0:
                    raise ValueError(f"Overlap tool did not produce a delta file: {name}")
                os.replace(generated, output)
            else:
                with temporary.open("wb") as stream:
                    subprocess.run(command, check=True, stdout=stream, stderr=errors)
                if name == "delta-filter" and temporary.stat().st_size == 0:
                    raise ValueError("delta-filter produced an invalid empty delta file")
                os.replace(temporary, output)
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

    def exclude_assembly_reads(self, ids):
        if self.validator: self.validator.assembly_reads = frozenset(ids)

    def configure_boundaries(self, base, seeds):
        from JunctionRepair import BoundaryVerifier
        self.validator = BoundaryVerifier(base, seeds, self.directory / "junctions")
        if self.validator.tool and (os.environ.get('DEGAP_GAP_BUDGET') or os.environ.get('CGAT_RESOURCE_BROKER')):
            # Keep the native tool hash. The helper is separately bound by
            # FamilyGap and forwards both screening and exact mapper invocations.
            import ResourceLeaseClient
            self.validator.tool = str(Path(ResourceLeaseClient.__file__).resolve())

    def diagnostic(self, left, right):
        return self.diagnostics.get((left, right), {})

    def __call__(self, left, right):
        stages = []
        accepted = []
        last_top_blocks = []
        sequences = None
        # An empty clipped comparison is not proof of no full-sequence overlap.
        for full in (False, True):
            matches, directory, stats, raw_blocks = self._compare(left, right, sequences=sequences)
            top_blocks = sorted(
                raw_blocks,
                key=lambda blk: (
                    -min(blk["left_end"] - blk["left_start"], blk["right_end"] - blk["right_start"]),
                    blk["left_start"],
                    blk["right_start"],
                ),
            )[:32]
            last_top_blocks = top_blocks
            reasons = []
            for candidate in matches:
                details = dict(candidate.evidence or {})
                details.update(stage="full" if full else "fast", adapter=self.contract["adapter"])
                if top_blocks:
                    details["alignment_blocks"] = top_blocks
                candidate = replace(candidate, evidence=details)
                if self.validator:
                    candidate, reason = self.validator(candidate, left, right, directory)
                    if candidate is None:
                        reasons.append(reason)
                        continue
                accepted.append(candidate)
            stages.append({"stage": "full" if full else "fast", "blocks": stats["blocks"], "rejections": stats,
                "candidates": len(accepted), "reason": "; ".join(sorted(set(reasons))) or (
                    "eligible_connection" if accepted else (
                        "non_terminal_alignment" if stats["nonterminal"] else
                        "overlap_below_minimum" if stats["short"] else
                        "inverted_alignment" if stats["inverted"] else "no_alignment"))})
            if full or accepted or (left.length <= self.tail_length and right.length <= self.tail_length):
                break
            left.verify()
            right.verify()
            sequences = read_sequence(left.path), read_sequence(right.path)
            # Overlaps longer than two tips can share *no* clipped bases.
            # Never infer absence from clipping, or prune a rejected forward
            # block that could turn terminal, chain, or pass boundary checks.
            if (not any(b['strand'] == '+' for b in raw_blocks)
                    and not _possible_forward_seed(*sequences)):
                stages[-1]['full_skipped'] = 'no_possible_forward_seed'
                break
        info = {"left_family": left.family, "left_version": left.number,
                "right_family": right.family, "right_version": right.number,
                "stages": stages, "status": "eligible" if accepted else "rejected",
                "reason": stages[-1]["reason"]}
        if last_top_blocks:
            info["alignment_blocks"] = last_top_blocks[:16]
        self.diagnostics[(left, right)] = info
        return accepted

    def _compare(self, left, right, *, sequences):
        full = sequences is not None
        if full:
            left_tail, right_tail = sequences
            offset = 0
        else:
            left_tail, offset = self._end(left, "left")
            right_tail, _ = self._end(right, "right")
        pair_id = fingerprint([left.sha256, left.length, right.sha256, right.length,
                               self.contract, "full" if full else "fast"])
        directory = self.directory / pair_id
        directory.mkdir(parents=True, exist_ok=True)
        paths = {}
        for side, sequence in (("left", left_tail), ("right", right_tail)):
            path = directory / (side + ".fa")
            content = f">{side}\n{sequence}\n"
            if path.exists():
                if path.read_text() != content:
                    raise ValueError(f"Cached overlap endpoint changed: {path}")
            else:
                path.write_text(content)
            paths[side] = path
        prefix = directory / "nucmer.pending"
        delta = directory / "alignment.delta"
        self._stage(directory, "nucmer",
                    [self.tools["nucmer"], "-c", "90", "-l", str(NUCMER_MIN_MATCH), "-p", str(prefix),
                     str(paths["right"]), str(paths["left"])],
                    [paths["right"], paths["left"]], delta,
                    generated=Path(str(prefix) + ".delta"))
        filtered = directory / "alignment.filtered.delta"
        self._stage(directory, "delta-filter",
                    [self.tools["delta-filter"], "-m", str(delta)], [delta], filtered)
        coords = directory / "alignment.coords"
        self._stage(directory, "show-coords",
                    [self.tools["show-coords"], "-TrHcl", str(filtered)], [filtered], coords)
        stats = {}
        raw_blocks = []
        allow_contain = (full or (offset == 0 and len(right_tail) == right.length))
        read_rescue = bool(getattr(self.validator, "sources", None))
        matches = parse_coords(coords, left, right, left_offset=offset,
                               left_tail_length=len(left_tail), right_tail_length=len(right_tail),
                               edge=self.edge, allow_containment=allow_contain,
                               diagnostics=stats, block_sink=raw_blocks, allow_read_rescue=read_rescue)
        if not matches and read_rescue:
            # Preserve the legacy short-overlap fallback, but never let its
            # lower identity floor bypass the medium-overlap gate.
            med_matches = parse_coords(
                coords, left, right, left_offset=offset,
                left_tail_length=len(left_tail), right_tail_length=len(right_tail),
                edge=self.edge, min_overlap=2000, allow_containment=allow_contain,
            )
            matches = [
                replace(m, evidence={**(m.evidence or {}), "requires_seam_read_support": True})
                for m in med_matches
                if m.overlap < 5000 and m.identity >= 97.0
            ]
        if (
            self.validator
            and getattr(self.validator, "sources", None)
            and getattr(self.validator, "baseline", None)
        ):
            for block in raw_blocks:
                evidence = tandem_dovetail(
                    left_tail,
                    right_tail,
                    block,
                    self.edge,
                    self.validator.baseline,
                    offset=offset,
                    initial=left.number == right.number == 0,
                )
                if evidence:
                    ls, le, rs, re = (
                        block[k] for k in ("left_start", "left_end", "right_start", "right_end")
                    )
                    matches.append(
                        Connection(
                            left.family,
                            left.number,
                            right.family,
                            right.number,
                            block["identity"],
                            min(le - ls, re - rs),
                            left.length - le + rs,
                            ls,
                            le,
                            rs,
                            re,
                            evidence,
                        )
                    )
        return matches, directory, stats, raw_blocks


def joined_sequence(connection, left, right):
    """Keep the left overlap copy and right continuation, using full coordinates.

    Trim tolerated unaligned gap-facing overhangs; never cut by overlap length
    alone (gapped alignments need not have equal spans).
    """
    from ExtensionFamilies import FamilySearch
    FamilySearch._validate_connection(connection, left, right)
    left.verify()
    right.verify()
    if (connection.evidence or {}).get("plan_path"):
        from JunctionRepair import load_plan, plan_sequence
        return plan_sequence(load_plan(connection.evidence))
    a, b = read_sequence(left.path), read_sequence(right.path)
    lc,rc=(connection.evidence or {}).get("tandem_cuts",(connection.left_end,connection.right_end))
    if not 0<=lc<=len(a) or not 0<=rc<=len(b): raise ValueError("Tandem seam out of range")
    return a[:lc] + b[rc:]
