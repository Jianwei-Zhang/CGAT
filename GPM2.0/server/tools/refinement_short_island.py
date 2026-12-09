"""Verification of DEGAP read receipts and the narrowly scoped known-base override.

All coordinates here are half-open except LGZ source locators and event inputs.
A missing scientific witness is a refusal; contradictory sealed hashes are errors.
"""

from __future__ import annotations

import hashlib
import itertools
import re
from dataclasses import dataclass, replace

try:
    from lgz_core.common import stable_id
    from refinement_path import COMPLEMENT, PathError, path_slice, source_blocks
except ModuleNotFoundError:
    from .lgz_core.common import stable_id
    from .refinement_path import COMPLEMENT, PathError, path_slice, source_blocks

try:
    from degap_core.bin.TandemTail import clean_core, genomic_unique
except ModuleNotFoundError:
    if __package__:
        from .degap_core.bin.TandemTail import clean_core, genomic_unique
    else:
        clean_core = genomic_unique = None

POLISHED = {"unanimous_full_span_consensus", "anchored_poa", "racon"}
SLIPPAGE = "repeat_slippage_unresolved_length"
LINEAGE = "island_not_proven_trim_residual"
CONSENSUS = "island_no_independent_consensus"
LOCUS = "island_locus_not_unique"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def hex64(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def require(condition, message):
    if not condition:
        raise PathError("Invalid DEGAP receipt: " + message)


def diagnostic(row):
    return (
        row.get("diagnostic_bridge") is not None
        or ((row.get("bridge") or {}).get("assessment") or {}).get("decision") == "diagnostic_only"
    )


def _validate_locus(proof, rows):
    if proof is None:
        return
    first, last = proof["gap_span0"]
    require(
        proof["policy"] == "outer-probes-v1"
        and hex64(proof["baseline_sha256"])
        and proof["chromosome"]
        and type(first) is type(last) is int
        and 0 <= first < last
        and isinstance(proof["molecules"], list),
        "locus binding",
    )
    remaining = {r["molecule_id"]: r for r in rows}
    for m in proof["molecules"]:
        r = remaining.pop(m["molecule_id"], None)
        require(
            r
            and hex64(m["molecule_sha256"])
            and len(m["sides"]) == 2
            and (r["strand"] == "-" or m["molecule_sha256"] == r["molecule_sha256"]),
            "locus molecule",
        )
        for i, (side, anchor) in enumerate(zip(m["sides"], r["anchors"])):
            x, y = side["wing_interval0"]
            require(
                0 <= x < y
                and (x == last if i else y == first)
                and side["anchors_bp"] >= 3000
                and 0.95 <= side["identity"] <= 1
                and 50 <= side["mapq"] <= 254
                and 0 <= anchor["clip"] <= 100
                and anchor["clip_mode"] != "repeat_tail"
                and (side["anchors_bp"], side["mapq"], side["identity"])
                == (anchor["bp"], anchor["mapq"], anchor["identity"]),
                "locus exterior",
            )
            probes = side["probes"]
            require(
                len(probes) >= 3
                and len({p["word"] for p in probes}) == len(probes)
                and all(
                    re.fullmatch("[ACGT]{31}", p["word"])
                    and x <= p["baseline_start0"] <= y - 31
                    and 0 <= p["oriented_read_start0"] <= r["molecule_length"] - 31
                    for p in probes
                ),
                "locus probes",
            )
            for key in ("baseline_start0", "oriented_read_start0"):
                positions = [p[key] for p in probes]
                require(
                    positions == sorted(set(positions)) and positions[-1] - positions[0] >= 2000, "locus probe order"
                )


def validate_receipt(value):
    bridge, withheld = value.get("bridge"), value.get("diagnostic_bridge")
    require(bridge is None or isinstance(bridge, dict), "bridge record")
    require(bridge is None or withheld is None, "delivered and diagnostic bridges coexist")
    if withheld is None and (bridge is None or "assessment" not in bridge):
        return  # Historical evidence is readable, not an island certificate.
    try:
        b = withheld if withheld is not None else bridge
        a = b["assessment"]
        diag = withheld is not None
        require(
            a["policy"] == "read-slippage-v1"
            and (a["decision"], a["reason"]) == (("diagnostic_only", SLIPPAGE) if diag else ("pass", None)),
            "decision",
        )
        require(
            hex64(a["proposal_sha256"]) and len(a["wing_sha256"]) == 2 and all(map(hex64, a["wing_sha256"])), "digest"
        )
        if diag:
            require(
                value["status"] != "closed"
                and value["winner"] is None
                and value["junction"] is None
                and value.get("integration_sequence") is None
                and "delivered_insert_sha256" not in b
                and not {"junction-integration.fa", "junction-evidence.json"}.intersection(value["artifacts"]),
                "diagnostic delivery",
            )
        else:
            require(
                value["status"] == "closed"
                and b["delivered_insert_sha256"] == a["proposal_sha256"]
                and value["winner"]["bridge_method"] == b["bridge_method"]
                and value["junction"]["mode"] == "gap",
                "winner",
            )
        rows = b["supporting_molecules"]
        votes = len(rows)
        require(
            b["selection_reason"]
            and votes
            and type(b["support_reads"]) is int
            and b["support_reads"] == votes
            and b["source"] in rows,
            "seed or votes",
        )
        polished = b["polish_method"] in POLISHED
        require(
            isinstance(b["polish_method"], str)
            and b["polish_method"]
            and b["bridge_method"] == ("spanning_read_consensus" if votes > 1 and polished else "spanning_read_single")
            and b["confidence_tier"] == ("multi_molecule" if votes > 1 else "single_strong_anchor"),
            "method",
        )
        for key in ("support_reads", "bridge_method", "confidence_tier", "alternative_clusters"):
            require(key not in value or value[key] == b[key], "summary " + key)
        ids, names = [r["molecule_id"] for r in rows], [r["id"] for r in rows]
        bands = [[r["length"] for r in rows]]
        require(all(type(n) is int and n > 0 for n in bands[0]), "nonpositive winner")
        maps = []
        for r in rows:
            require(
                hex64(r["molecule_sha256"])
                and hex64(r["sha256"])
                and r["strand"] in {"+", "-"}
                and 0 <= r["start"] < r["end"] <= r["molecule_length"]
                and r["end"] - r["start"] == r["length"],
                "molecule",
            )
            l, h = r["anchors"]
            require(all(type(p["mapq"]) is int and 0 <= p["mapq"] <= 254 for p in (l, h)), "anchor MAPQ")
            maps.append(min(l["mapq"], h["mapq"]))
        for alt in b["alternative_clusters"]:
            band = alt["lengths"]
            require(
                band
                and len(alt["molecules"]) == len(alt["molecule_ids"]) == len(band)
                and all(type(n) is int and (n > 0) == (band[0] > 0) for n in band),
                "alternative lengths",
            )
            ids.extend(alt["molecule_ids"])
            names.extend(alt["molecules"])
            bands.append(band)
        for group in (ids, names):
            require(all(isinstance(i, str) and i for i in group) and len(set(group)) == len(group), "duplicate voter")
        for band in bands:
            require(max(band) - min(band) <= max(5, abs(min(band)) * 0.05), "length cluster")
        ordered = sorted((min(band), max(band)) for band in bands)
        require(
            all(
                (start > 0) != (other > 0) or other - start > max(5, abs(start) * 0.05)
                for (start, _), (other, _) in itertools.pairwise(ordered)
            ),
            "split length clusters",
        )
        require(all(end < other for (_, end), (other, _) in itertools.pairwise(ordered)), "overlapping length clusters")
        positive = [band for band in bands if min(band) > 0]
        n, k, s = sum(map(len, positive)), len(positive), sum(len(g) == 1 for g in positive)
        lo, hi = min(map(min, positive)), max(map(max, positive))
        for key, count in {
            "positive_voters": n,
            "winner_votes": votes,
            "positive_clusters": k,
            "singleton_clusters": s,
            "min_bp": lo,
            "max_bp": hi,
            "best_paired_mapq": max(maps),
        }.items():
            require(type(a[key]) is int and a[key] == count, key)
        severe = n >= 12 and 5 * votes <= n and k >= 6 and 2 * s >= k and hi >= 10 * lo
        require(
            a["severe_dispersion"] is severe
            and type(a["seed_top10_5mer_fraction"]) in (float, int)
            and 0 <= a["seed_top10_5mer_fraction"] <= 1
            and len(a["wing_no_complex_block"]) == 2
            and all(t is None or type(t) is bool for t in a["wing_no_complex_block"]),
            "slippage metrics",
        )
        proof = a["locus_proof"]
        _validate_locus(proof, rows)
        should_withhold = (
            severe
            and not polished
            and (b["polish_method"] == "low_complexity_not_polished" or a["seed_top10_5mer_fraction"] >= 0.60)
            and (a["wing_no_complex_block"] == [True, True] or max(maps) < 55)
            and (not proof or len(proof["molecules"]) < 2)
        )
        require(diag == should_withhold, "decision contradicts measured dispersion")
        if not polished or b["polish_method"] == "unanimous_full_span_consensus":
            require(b["source"]["sha256"] == a["proposal_sha256"], "seed hash")
        if b["polish_method"] == "unanimous_full_span_consensus":
            require(all(r["sha256"] == a["proposal_sha256"] for r in rows), "unanimous insert hashes")
    except (KeyError, TypeError, IndexError, ValueError) as exc:
        if isinstance(exc, PathError):
            raise
        raise PathError("Malformed assessed DEGAP bridge") from exc


@dataclass
class IslandContext:
    final_path: dict
    baseline_path_sha256: str
    baseline_fasta_sha256: str
    selection: dict
    events: list
    lineage_artifact_hashes: dict
    read_files: dict
    unique_words: set
    protection_id: str | None = None


def census(path, edits):
    words = set()
    for edit in edits:
        if len(edit.gap_ids) != 2 or edit.tool != "degap":
            continue
        a = (edit.evidence.get("bridge") or {}).get("assessment") or {}
        for m in (a.get("locus_proof") or {}).get("molecules", []):
            for side in m["sides"]:
                words.update(p["word"] for p in side["probes"])
    return genomic_unique(path, words) if words else set()


def _mounted(ctx, chrom, segment):
    """Find exactly one selected Q0 root, including its published evidence ID."""
    if ctx.selection.get("schema") != "lgz_q0_selection_artifact_v1":
        return
    d = ctx.selection["construction"]
    src = segment["source"]
    key = {k: src[k] for k in ("dataset", "contig")}
    a, b = src["start"] - 1, src["end"]
    matches = []
    searches = list(d["searches"].items())
    for item in d.get("primary_fallback", {}).get("records", []):
        if "path" in item:
            searches.append((item["record"], item))
        elif item.get("source") == key:
            return
    for name, search in searches:
        path = search["path"]
        if not path:
            continue
        pos = 0
        for i, item in enumerate(path["slices"]):
            start, end = item["interval"]["start"], item["interval"]["end"]
            if item["source"] == key and a < end and start < b:
                if name != chrom or item["orientation"] != src["orientation"] or not start <= a < b <= end:
                    return
                pid = item["placement_id"]
                sid = stable_id("q0-source", [name, i, pid, start, end])
                if segment["evidence_ids"] != [stable_id("ev-q0-selection", [sid, d["selector_identity"]])]:
                    return
                offset = a - start if src["orientation"] == "+" else end - b
                matches.append(((pid, pos, pos + end - start, pos + offset, pos + offset + b - a), start, end))
            pos += end - start
            if i < len(path["joins"]):
                pos += path["joins"][i]["n_bp"]
    if len(matches) != 1:
        return
    match, lo, hi = matches[0]
    pid = match[0]
    if d["schema"] in {"lgz_q0_dataset_backbone_v1", "lgz_q0_dataset_backbone_v2"}:
        # Current dataset-backbone uses a six-field placement, not the historical
        # placements[] table. Never promote one informative slice of a larger mount.
        if pid != [chrom, key["dataset"], key["contig"], lo, hi, src["orientation"]]:
            return
        entry = d["reference_row_index"][key["dataset"]][key["contig"]]
        if isinstance(entry, dict):
            arms = [arm for arm in entry["arms"] if arm["lo"] < b and a < arm["hi"]]
            if len(arms) != 1 or [arms[0][k] for k in ("lo", "hi", "target", "strand")] != [
                lo,
                hi,
                chrom,
                src["orientation"],
            ]:
                return
            entry = arms[0]["rows"]
        # Any overlapping indexed PAF hull is conservatively disqualifying;
        # we never infer an unsupported subinterval inside a gapped alignment.
        if not entry or any(x < b and a < y for x, y, offset in entry):
            return
    elif d["schema"] == "lgz_q0_construction_v1":
        placements = [p for p in d["placements"] if p["placement_id"] == pid]
        if len(placements) != 1:
            return
        p = placements[0]
        if (
            p["source"] != key
            or p["chromosome"] != chrom
            or p["orientation"] != src["orientation"]
            or p["interval"] != {"start": lo, "end": hi}
        ):
            return
        for p in d["placements"]:
            if p["source"] == key and any(v["start"] < b and a < v["end"] for v in p["anchor_intervals"]):
                return
    else:
        return
    return match


def _project(interval, operations):
    """Project an untouched interval through one simultaneous LGZ edit phase."""
    a, b = interval
    cursor = shift = 0
    for x, y, length in sorted(operations):
        if not cursor <= x < y or length < 0 or (a < y and x < b):
            return
        if y <= a:
            shift += length - (y - x)
        cursor = y
    return a + shift, b + shift


def _project_kept(interval, event):
    """Project an untouched interval through one retain_components event."""
    if event["status"] != "accepted":
        return interval
    edit = event.get("edit") or {}
    if edit.get("operation") != "retain_components":
        return
    connector = edit.get("connector_length")
    kept = edit.get("kept_intervals")
    if type(connector) is not int or connector < 0 or not isinstance(kept, list) or not kept:
        return
    x, y = interval
    pos = prev = 0
    projected = None
    for item in kept:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return
        left, right = item
        if type(left) is not int or type(right) is not int or not prev < left <= right:
            return
        if left - 1 <= x and y <= right:
            projected = (pos + x - left + 1, pos + y - left + 1)
        pos += right - left + 1 + connector
        prev = right
    return projected


def lineage(ctx, edit, region, catalog, island):
    chrom = edit.chromosome
    segments = next(c["segments"] for c in ctx.final_path["chromosomes"] if c["chr"] == chrom)
    pieces = path_slice(segments, *region)
    if len(pieces) != 1 or pieces[0]["kind"] != "source" or pieces[0].get("event_id") or "parent_interval" in pieces[0]:
        return
    segment = pieces[0]
    mounted = _mounted(ctx, chrom, segment)
    if not mounted:
        return
    pid, start, end, a, b = mounted
    removed = end - start - (b - a)
    if 10 * removed < 9 * (end - start) or (a == start) == (b == end):
        return
    clip = (b, end) if a == start else (start, a)
    src = segment["source"]
    # Repeated Final Path placements cannot be disambiguated by matching DNA.
    copies = [
        s
        for c in ctx.final_path["chromosomes"]
        for s in c["segments"]
        if (t := s.get("source"))
        and (src["dataset"], src["contig"]) == (t["dataset"], t["contig"])
        and src["start"] <= t["end"]
        and t["start"] <= src["end"]
    ]
    if len(copies) != 1:
        return
    old = b"".join(source_blocks(src, catalog))
    require(old == island, "original source slice differs from baseline")
    sources = catalog.source_rows({(src["dataset"], src["contig"])})
    phase = [[], [], [], []]  # Q0 structural, Q1 structural, first refill, second refill
    clips, filters, prunes, terminals = [], [], {}, {}
    for e in ctx.events:
        donor = e.get("source") or {}
        if (
            e["status"] in {"accepted", "superseded"}
            and (donor.get("dataset"), donor.get("contig")) == (src["dataset"], src["contig"])
            and donor["start"] <= src["end"]
            and src["start"] <= donor["end"]
        ):
            return  # This source interval has another evidenced placement.
        if e["chr"] != chrom:
            continue
        op = e.get("edit", {})
        if e["status"] in {"accepted", "superseded"}:
            for removed_slice in op.get("replaced_source_segments", []):
                if (
                    (removed_slice.get("dataset_name"), removed_slice.get("contig_name")) == (src["dataset"], src["contig"])
                    and removed_slice["source_start"] <= src["end"]
                    and src["start"] <= removed_slice["source_end"]
                ):
                    return
        if e["stage"] == "step2" and e["action"] == "filter_component":
            if e.get("reason") == "pruned_isolated_micro_fragment":
                pass_name = op.get("pass")
                if (
                    e["status"] != "accepted"
                    or op.get("operation") != "retain_components"
                    or pass_name not in {"pre_round2", "post_round2"}
                    or pass_name in prunes
                    or not filters
                    or (pass_name == "pre_round2" and (phase[3] or "post_round2" in prunes))
                ):
                    return
                prunes[pass_name] = e
            else:
                filters.append(e)
            continue
        if e["status"] not in {"accepted", "superseded"}:
            continue
        if e["stage"] == "step3":
            side = op.get("terminal")
            if (
                e["action"] != "extend_telomere"
                or not donor
                or op.get("operation") != "replace_terminal"
                or side not in {"5prime", "3prime"}
                or side in terminals
            ):
                return
            terminals[side] = (op["q2_cut_after"], donor["end"] - donor["start"] + 1)
            continue
        if op.get("operation") != "replace_interval":
            return
        x, y = op["input_start"] - 1, op["input_end"]
        space = op.get("input_coordinate_space")
        if e["stage"] == "step1" and space == "q0_1_based_closed" and op["replacement_kind"] in {"none", "gap"}:
            if (
                (max(start, x), min(end, y)) == clip
                and e["action"] in {"delete", "correct_boundary", "patch", "replace"}
                and e["status"] == "accepted"
                and e["q_before"]["version"] == "q0"
                and (x + 1, y) == (e["q_before"]["start"], e["q_before"]["end"])
            ):
                clips.append(e)
            phase[0].append((x, y, op["replacement_length"]))
        elif e["stage"] == "step2" and space == "q1_1_based_closed" and op["replacement_kind"] in {"none", "gap"}:
            phase[1].append((x, y, op["replacement_length"]))
        elif e["stage"] == "step2" and e["action"] == "refill" and space == "step2_corrected_1_based_closed" and donor:
            if filters and "post_round2" in prunes:
                return
            phase[3 if filters else 2].append((x, y, donor["end"] - donor["start"] + 1))
        else:
            return
    if len(clips) != 1 or len(filters) != 1:
        return
    f = filters[0]
    if f["status"] not in {"accepted", "unresolved"} or f["edit"]["operation"] != "retain_components":
        return
    interval = (a, b)
    for operations in phase[:3]:
        interval = _project(interval, operations)
        if interval is None:
            return
    x, y = interval
    p = f["edit"].get("q0_protection", {})
    if (
        not p.get("authorization_id")
        or [x + 1, y] not in p["retained_components"]
        or (ctx.protection_id and p["authorization_id"] != ctx.protection_id)
    ):
        return
    interval = _project_kept(interval, f)
    if interval is None:
        return
    if "pre_round2" in prunes:
        interval = _project_kept(interval, prunes["pre_round2"])
        if interval is None:
            return
    # Unknown coordinate shifts after the filter are not permission to assume
    # that a similarly sized protected component was the Final Path island.
    q2 = _project(interval, phase[3])
    if not q2:
        return
    if "post_round2" in prunes:
        q2 = _project_kept(q2, prunes["post_round2"])
        if q2 is None:
            return
    cut, added = terminals.get("5prime", (0, 0))
    if cut > q2[0] or ("3prime" in terminals and terminals["3prime"][0] < q2[1]):
        return
    if (q2[0] + added - cut, q2[1] + added - cut) != region:
        return
    return {
        "original_source_slices": [src],
        "origin_source_sha256": sources[0]["fasta_sha256"],
        "q0_placement_id": pid,
        "step1_event_id": clips[0]["event_id"],
        "step2_filter_event_id": f["event_id"],
        "lineage_artifact_hashes": ctx.lineage_artifact_hashes,
        "mounted_bp": end - start,
        "removed_bp": removed,
    }


def read_locators(shared, edits):
    """Resolve only nominated voters against the bound CGAT read conversion."""
    import csv
    import gzip
    from pathlib import Path

    wanted = {}
    for e in edits:
        b = e.evidence.get("bridge") or {}
        proof = (b.get("assessment") or {}).get("locus_proof")
        if proof and len(e.gap_ids) == 2:
            voters = {m["molecule_id"] for m in proof["molecules"]}
            for r in b["supporting_molecules"]:
                if r["molecule_id"] in voters:
                    wanted.setdefault(r["platform"], set()).add(r["id"])
    found = {}
    for platform, names in wanted.items():
        if platform not in shared:
            continue
        fasta = Path(shared[platform]["fasta"])
        with gzip.open(fasta.parent / "read_ids.tsv.gz", "rt") as stream:
            originals = {
                r["converted_id"]: r["original_id"].split()[0]
                for r in csv.DictReader(stream, delimiter="\t")
                if r["converted_id"] in names
            }
        with Path(str(fasta) + ".fai").open() as index:
            for line in index:
                name, length, offset, width, _ = line.split()
                if name in originals and length == width:  # conversion has one sequence line per record
                    found[platform, name] = (originals[name], fasta, int(offset), int(length))
    return found


def _side(anchor, side, wing, origin, read, strand, left, unique, cores):
    if (
        anchor["strand"] != strand
        or anchor["bp"] < 3000
        or not 50 <= anchor["mapq"] <= 254
        or not 0.95 <= anchor["identity"] <= 1
        or not 0 <= anchor["clip"] <= 100
        or anchor["clip_mode"] not in {"exact", "tolerant_clip"}
        or (side["anchors_bp"], side["mapq"], side["identity"]) != (anchor["bp"], anchor["mapq"], anchor["identity"])
    ):
        return False
    x, y = anchor["target"]
    q, end = anchor["query"]
    if strand == "-":
        q, end = len(read) - end, len(read) - q
    if not 0 <= x < y <= len(wing) or not 0 <= q < end <= len(read):
        return False
    clip = len(wing) - y if left else x
    if clip != anchor["clip"] or anchor["cut"] != (end + clip if left else q - clip):
        return False
    t, exact, aligned, bases = x, 0, 0, 0
    runs = []
    cigar = re.findall(r"([1-9][0-9]*)([=XID])", anchor["cigar"])
    if "".join(n + op for n, op in cigar) != anchor["cigar"]:
        return False
    for n, op in cigar:
        n = int(n)
        if op == "=":
            if read[q : q + n] != wing[t : t + n]:
                return False
            runs.append((t, t + n, q))
            exact += n
        if op in "=X":
            aligned += n
        bases += n
        q += n if op != "D" else 0
        t += n if op != "I" else 0
    if (t, q) != (y, end) or aligned != anchor["bp"] or not bases or abs(exact / bases - anchor["identity"]) > 1e-9:
        return False
    probes = side["probes"]
    positions, offsets, words = [], [], set()
    for p in probes:
        w, pos, j = p["word"], p["baseline_start0"] - origin, p["oriented_read_start0"]
        if (
            not re.fullmatch("[ACGT]{31}", w)
            or w not in unique
            or w in words
            or not any(a <= pos <= b - 31 and j == u + pos - a for a, b, u in runs)
            or wing[pos : pos + 31] != w.encode()
            or read[j : j + 31] != w.encode()
        ):
            return False
        # Native nominations come only from tiled clean 3-kb aligned cores.
        starts = {x + (pos - x) // 3000 * 3000, y - 3000}
        for start in starts:
            if x <= start <= pos <= start + 3000 - 31 and start + 3000 <= y:
                core = wing[start : start + 3000]
                if core not in cores:
                    cores[core] = clean_core(core.decode())
                if cores[core]:
                    break
        else:
            return False
        words.add(w)
        positions.append(pos)
        offsets.append(j)
    return (
        len(words) >= 3
        and positions == sorted(set(positions))
        and offsets == sorted(set(offsets))
        and positions[-1] - positions[0] >= 2000
        and offsets[-1] - offsets[0] >= 2000
    )


def placed(ctx, edit, baseline, proof, bridge):
    require(proof["baseline_sha256"] == ctx.baseline_fasta_sha256, "locus baseline digest")
    if proof["chromosome"] != edit.chromosome or proof["gap_span0"] != [edit.start, edit.end]:
        return False
    a = bridge["assessment"]
    nc = edit.evidence["native_coordinates"]
    # Assessment hashes the original family inputs, not the cropped mapping windows.
    exteriors = [(edit.start - nc["left_flank_len"], edit.start), (edit.end, edit.end + nc["right_flank_len"])]
    for (x, y), expected in zip(exteriors, a["wing_sha256"]):
        h = hashlib.sha256()
        for block in baseline.blocks(edit.chromosome, x, y):
            h.update(block.upper())
        require(h.hexdigest() == expected, "original wing digest")
    voters = {r["molecule_id"]: r for r in bridge["supporting_molecules"]}
    qualified, cores = set(), {}
    for m in proof["molecules"]:
        r = voters[m["molecule_id"]]
        loc = ctx.read_files.get((r["platform"], r["id"]))
        if not loc:
            continue
        original, fasta, offset, size = loc
        require(original == m["molecule_id"], "original read ID")
        with fasta.open("rb") as f:
            f.seek(offset)
            raw = f.read(size).upper()
        if sha(raw) != r["molecule_sha256"]:
            raw = raw.translate(COMPLEMENT)[::-1]
        require(sha(raw) == r["molecule_sha256"] and len(raw) == r["molecule_length"], "read source hash")
        read = raw if r["strand"] == "+" else raw.translate(COMPLEMENT)[::-1]
        require(sha(read) == m["molecule_sha256"], "oriented proof hash")
        start, end = r["start"], r["end"]
        if r["strand"] == "-":
            start, end = size - end, size - start
        require(
            sha(read[start:end]) == r["sha256"] and [p["cut"] for p in r["anchors"]] == [start, end], "winning insert"
        )
        for i, side in enumerate(m["sides"]):
            x, y = side["wing_interval0"]
            if not (
                (edit.start - nc["left_flank_len"] <= x < y == edit.start)
                if i == 0
                else (edit.end == x < y <= edit.end + nc["right_flank_len"])
            ):
                break
            wing = baseline.fetch(edit.chromosome, x, y).upper()
            if not _side(r["anchors"][i], side, wing, x, read, r["strand"], i == 0, ctx.unique_words, cores):
                break
        else:
            qualified.add(m["molecule_id"])
    return len(qualified) >= 3


def short_island(edit, baseline, catalog, gaps, context):
    """Called only for an unsplit part after successful exact-island tracing."""
    e = edit.evidence
    j = e.get("junction") or {}
    if (
        edit.tool != "degap"
        or e.get("method") != "sealed_family_junction"
        or not hex64(e.get("family_manifest_sha256"))
        or j.get("mode") != "gap"
        or any(
            j.get(k) != 0 for k in ("left_replace_bases", "right_replace_bases", "overlap_trim", "flank_length_delta")
        )
    ):
        return None, CONSENSUS
    if (
        len(gaps) != 2
        or tuple(g.gap_id for g in gaps) != edit.gap_ids
        or (edit.start, edit.end) != (gaps[0].start, gaps[1].end)
    ):
        return None, LINEAGE
    region = gaps[0].end, gaps[1].start
    if not 1 <= region[1] - region[0] < 2500 or not context:
        return None, LINEAGE
    island = baseline.fetch(edit.chromosome, *region).upper()
    if not re.fullmatch(b"[ACGT]+", island):
        return None, LINEAGE
    bridge = e.get("bridge") or {}
    a = bridge.get("assessment") or {}
    if (
        a.get("policy") != "read-slippage-v1"
        or a.get("decision") != "pass"
        or a.get("severe_dispersion") is not False
        or bridge.get("confidence_tier") != "multi_molecule"
        or bridge.get("bridge_method") != "spanning_read_consensus"
        or bridge.get("polish_method") not in POLISHED
        or a["winner_votes"] < 3
        or a["winner_votes"] <= max((len(alt["lengths"]) for alt in bridge["alternative_clusters"]), default=0)
    ):
        return None, CONSENSUS
    h = hashlib.sha256()
    carry, length, reverse = b"", 0, island.translate(COMPLEMENT)[::-1]
    for block in source_blocks(edit.replacement, catalog):
        data = carry + block
        if island in data or reverse in data or not re.fullmatch(b"[ACGT]+", block):
            return None, LINEAGE
        carry = data[1 - len(island) :] if len(island) > 1 else b""
        length += len(block)
        h.update(block)
    if not length or length != j.get("gap_length"):
        return None, CONSENSUS
    digest = h.hexdigest()
    require(digest == a["proposal_sha256"] == bridge["delivered_insert_sha256"], "integrated consensus hash")
    try:
        origin = lineage(context, edit, region, catalog, island)
    except (KeyError, IndexError, TypeError, StopIteration):
        origin = None  # Incomplete historical lineage cannot grant authority.
    if not origin:
        return None, LINEAGE
    proof = a["locus_proof"]
    if not proof or not placed(context, edit, baseline, proof, bridge):
        return None, LOCUS
    audit = dict(
        policy="short-island-bridge-v1",
        decision="replaced",
        parent_native_edit_id=edit.edit_id,
        baseline_fasta_sha256=context.baseline_fasta_sha256,
        baseline_path_sha256=context.baseline_path_sha256,
        gap_ids=list(edit.gap_ids),
        island_interval0=list(region),
        island_sequence=island.decode(),
        island_sha256=sha(island),
        native_interval0=[edit.replacement["start"] - 1, edit.replacement["end"]],
        consensus_sha256=digest,
        family_manifest_sha256=e["family_manifest_sha256"],
        locus_proof=proof,
        **origin,
    )
    return replace(edit, evidence={**e, "method": "short_island_bridge", "short_island_bridge": audit}), None
