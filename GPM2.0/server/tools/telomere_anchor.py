"""Anchor-relative Telomere attachment certificates, portable objects, and v1 conversion.

Certifies every chromosome end on the actual chosen Server parent path so App Full
and Light can attach eligible L/R extensions onto a mixed working chromosome without
relying on whole-parent chromosome lengths or hashes.
"""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import re
import tempfile
from typing import Any
import zipfile

from lgz_step3 import END_SEARCH_WINDOW as W
from refinement_policy import (
    SHA256_RE,
    canonical_sha256,
    canonical_tool,
    canonical_utf8_json,
)
from run_orchestration import sha256_file
try:
    from runtime_verification import FAST_STAT_MIN_BYTES, strict_verify
except ModuleNotFoundError:
    from .runtime_verification import FAST_STAT_MIN_BYTES, strict_verify
from telomere_admission import molecule_count, score
from telomere_path import Genome

VERSION_SCHEMA = "cgat.telomere-auto-version.v1"
ANCHOR_SCHEMA = "cgat.telomere-anchor-certificate.v1"
CANDIDATE_ROWS_SCHEMA = "cgat.telomere-candidate-rows.v1"
ADMISSION_VERSION = 1
DNA_RE = re.compile(rb"^[ACGTRYSWKMBDHVN]+$")


def _molecule_id(row: dict[str, Any]) -> str:
    name = str(row.get("original_id", "")).split()[0]
    parts = name.split("/")
    return "/".join(parts[:2]) if len(parts) >= 3 and parts[1].isdigit() else name


def _load_parent_sources(parent_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    sources_path = parent_dir / "sources.tsv"
    if sources_path.is_symlink() or not sources_path.is_file():
        return {}
    mapping: dict[tuple[str, str], dict[str, Any]] = {}
    with sources_path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            dataset = row.get("dataset")
            contig = row.get("contig")
            if not dataset or not contig:
                continue
            mapping[(dataset, contig)] = {
                "length": int(row["length"]) if row.get("length") else None,
                "origin": row.get("origin"),
                "fasta_sha256": row.get("fasta_sha256"),
            }
    return mapping


def _source_slice_coords(
    source: dict[str, Any], seg_len: int, local_a: int, local_b: int
) -> tuple[int, int]:
    """Map [local_a, local_b) in segment chromosome-output coords to 0-based source [s0, e0)."""
    start0 = int(source["start"]) - 1
    end0 = int(source["end"])
    if end0 - start0 != seg_len:
        raise ValueError("parent path segment length disagrees with source interval")
    if source["orientation"] == "+":
        return start0 + local_a, start0 + local_b
    if source["orientation"] == "-":
        return end0 - local_b, end0 - local_a
    raise ValueError(f"invalid source orientation: {source['orientation']!r}")


def _certify_end(
    chrom: str,
    side: str,
    chrom_len: int,
    segments: list[dict[str, Any]],
    parent_genome: Genome,
    source_map: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    if not segments:
        raise ValueError(f"parent chromosome {chrom} has no path segments")
    boundary = segments[0] if side == "L" else segments[-1]
    parent_cut = 0 if side == "L" else chrom_len
    kind = boundary.get("kind")
    seg_len = int(boundary.get("length", 0))
    if seg_len <= 0:
        raise ValueError(f"invalid boundary segment length on {chrom}.{side}")

    # Physical boundary check: never skip a terminal gap!
    if kind == "gap":
        boundary_desc = {
            "segment_id": boundary["segment_id"],
            "kind": "gap",
            "length": seg_len,
            "orientation": None,
            "origin": None,
            "event_id": boundary.get("event_id"),
            "source": None,
        }
        attachable = False
        reason: str | None = "terminal_gap"
    else:
        src = boundary.get("source")
        if not isinstance(src, dict):
            raise ValueError(f"non-gap boundary segment lacks source on {chrom}.{side}")
        dataset = str(src["dataset"])
        contig = str(src["contig"])
        start = int(src["start"])
        end = int(src["end"])
        orient = str(src["orientation"])
        if orient not in ("+", "-") or start < 1 or end < start or (end - start + 1) != seg_len:
            raise ValueError(f"invalid boundary source coordinates on {chrom}.{side}")
        start0, end0 = start - 1, end
        # L cut is lo (start0) on +, hi (end0) on -; R is the reverse.
        if side == "L":
            source_cut = start0 if orient == "+" else end0
        else:
            source_cut = end0 if orient == "+" else start0
        meta = source_map.get((dataset, contig), {})
        source_sha = meta.get("fasta_sha256")
        if source_sha is not None and not SHA256_RE.fullmatch(source_sha):
            raise ValueError(f"invalid source_object_sha256 for {dataset}:{contig}")
        boundary_desc = {
            "segment_id": boundary["segment_id"],
            "kind": kind,
            "length": seg_len,
            "orientation": orient,
            "origin": meta.get("origin"),
            "event_id": boundary.get("event_id"),
            "source": {
                "dataset": dataset,
                "contig": contig,
                "start": start,
                "end": end,
                "start0": start0,
                "end0": end0,
                "orientation": orient,
                "source_object_sha256": source_sha,
                "source_cut": source_cut,
            },
        }
        attachable = True
        reason = None

    # Build ordered source-slice witnesses covering the admission terminal window [win_a, win_b).
    win_len = min(W, chrom_len)
    win_a, win_b = (0, win_len) if side == "L" else (chrom_len - win_len, chrom_len)
    win_seq = parent_genome.seq(chrom, win_a, win_b).upper()
    context_sha = hashlib.sha256(win_seq).hexdigest()

    ordered_slices: list[dict[str, Any]] = []
    cursor = 0
    for seg in segments:
        slen = int(seg["length"])
        seg_a, seg_b = cursor, cursor + slen
        cursor = seg_b
        ov_a = max(seg_a, win_a)
        ov_b = min(seg_b, win_b)
        if ov_a >= ov_b:
            continue
        local_a, local_b = ov_a - seg_a, ov_b - seg_a
        slice_seq = parent_genome.seq(chrom, ov_a, ov_b).upper()
        slice_sha = hashlib.sha256(slice_seq).hexdigest()
        skind = seg.get("kind")
        if skind == "gap":
            src_witness = None
            orient_val = None
        else:
            src = seg["source"]
            s0, e0 = _source_slice_coords(src, slen, local_a, local_b)
            meta = source_map.get((src["dataset"], src["contig"]), {})
            orient_val = src["orientation"]
            src_witness = {
                "dataset": src["dataset"],
                "contig": src["contig"],
                "start0": s0,
                "end0": e0,
                "orientation": orient_val,
                "source_object_sha256": meta.get("fasta_sha256"),
            }
        ordered_slices.append(
            {
                "segment_id": seg["segment_id"],
                "kind": skind,
                "interval_in_chr": [ov_a, ov_b],
                "length": ov_b - ov_a,
                "orientation": orient_val,
                "slice_sha256": slice_sha,
                "source": src_witness,
            }
        )
    if cursor != chrom_len:
        raise ValueError(f"parent path segments total {cursor} != chromosome length {chrom_len} for {chrom}")

    return {
        "chrom": chrom,
        "side": side,
        "parent_cut": parent_cut,
        "attachable": attachable,
        "reason": reason,
        "boundary_segment": boundary_desc,
        "protected_context": {
            "window_length": win_len,
            "parent_window_interval": [win_a, win_b],
            "context_sha256": context_sha,
            "ordered_slices": ordered_slices,
        },
    }


def compute_coupled_end_matrix(
    parent_genome: Genome,
    accepted_by_tool: dict[str, dict[str, bytes]],
    before_signals: dict[str, dict[str, Any]],
    rules: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """For short chromosomes (len < W), certify every L/R tool combination including None."""
    matrix: dict[str, list[dict[str, Any]]] = {}
    tools = sorted(accepted_by_tool.keys())
    for chrom, (_, n, _) in parent_genome.records.items():
        if n >= W:
            continue
        left_tools = [t for t in tools if (chrom + ".L") in accepted_by_tool[t]]
        right_tools = [t for t in tools if (chrom + ".R") in accepted_by_tool[t]]
        if not left_tools and not right_tools:
            continue
        body = parent_genome.seq(chrom, 0, n)
        before_l = bool(before_signals[chrom + ".L"]["present"])
        before_r = bool(before_signals[chrom + ".R"]["present"])
        combos: list[dict[str, Any]] = []
        for lc in [None, *left_tools]:
            lseq = accepted_by_tool[lc][chrom + ".L"] if lc is not None else b""
            for rc in [None, *right_tools]:
                rseq = accepted_by_tool[rc][chrom + ".R"] if rc is not None else b""
                combined = lseq + body + rseq
                lwin = combined[:W]
                rwin = combined[-W:]
                lsig = score(lwin, "L", rules)
                rsig = score(rwin, "R", rules)
                if lc is not None:
                    l_ok = bool(lsig["present"]) and any(
                        a < len(lseq) for a, _ in lsig["report_signal_intervals"]
                    )
                else:
                    l_ok = bool(lsig["present"]) == before_l
                if rc is not None:
                    r_ok = bool(rsig["present"]) and any(
                        b > len(rwin) - len(rseq) for _, b in rsig["report_signal_intervals"]
                    )
                else:
                    r_ok = bool(rsig["present"]) == before_r
                combos.append(
                    {
                        "left": lc,
                        "right": rc,
                        "compatible": bool(l_ok and r_ok),
                        "left_present": bool(lsig["present"]),
                        "right_present": bool(rsig["present"]),
                    }
                )
        matrix[chrom] = combos
    return matrix


def certify_parent_anchors(
    parent_dir: Path,
    parent_genome: Genome,
    lineage: dict[str, Any],
    *,
    coupled_end_matrix: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """Build cgat.telomere-anchor-certificate.v1 from the chosen Server parent directory.

    Returns None only if parent final_path.json is an unpopulated mock without chromosomes.
    Raises ValueError on malformed or inconsistent real parent paths.
    """
    fp_path = parent_dir / "final_path.json"
    if fp_path.is_symlink() or not fp_path.is_file():
        return None
    fp = json.loads(fp_path.read_bytes().decode("utf-8"))
    chroms = fp.get("chromosomes")
    if not isinstance(chroms, list) or not chroms:
        return None
    source_map = _load_parent_sources(parent_dir)
    by_chr = {c["chr"]: c for c in chroms}
    if list(by_chr.keys()) != list(parent_genome.records.keys()):
        raise ValueError("parent final_path.json chromosome inventory differs from parent FASTA")

    total_genome_bp = sum(n for _, n, _ in parent_genome.records.values())
    fast_sha_reuse = (not strict_verify()) and (total_genome_bp >= FAST_STAT_MIN_BYTES)

    cert_chroms: list[dict[str, Any]] = []
    for chrom, (_, n, _) in parent_genome.records.items():
        c = by_chr[chrom]
        declared_len = c.get("length") if "length" in c else c.get("q4_length")
        if declared_len != n:
            raise ValueError(f"parent final_path.json length {declared_len} != FASTA length {n} for {chrom}")
        declared_sha = c.get("sha256") if "sha256" in c else c.get("q4_sha256")
        if fast_sha_reuse and isinstance(declared_sha, str) and bool(SHA256_RE.fullmatch(declared_sha)):
            chr_sha = declared_sha
        else:
            # Stream chromosome uppercase DNA SHA-256 in bounded 1 MiB chunks.
            h = hashlib.sha256()
            for off in range(0, n, 1 << 20):
                h.update(parent_genome.seq(chrom, off, min(n, off + (1 << 20))).upper())
            chr_sha = h.hexdigest()
            if declared_sha is not None and declared_sha != chr_sha:
                raise ValueError(f"parent final_path.json sha256 disagrees with parent FASTA for {chrom}")
        segments = c["segments"]
        cert_chroms.append(
            {
                "chrom": chrom,
                "parent_chr_length": n,
                "parent_chr_sha256": chr_sha,
                "ends": {
                    "L": _certify_end(chrom, "L", n, segments, parent_genome, source_map),
                    "R": _certify_end(chrom, "R", n, segments, parent_genome, source_map),
                },
            }
        )

    return {
        "schema": ANCHOR_SCHEMA,
        "schema_version": 1,
        "parent": {
            "parent_id": lineage["parent_id"],
            "parent_tx": lineage["parent_tx"],
            "path_file_sha256": lineage["path_sha256"],
            "assembly_file_sha256": lineage["assembly_sha256"],
        },
        "window_bp": W,
        "chromosomes": cert_chroms,
        "coupled_end_matrix": coupled_end_matrix or {},
    }


def sanitize_signal(sig: dict[str, Any] | None) -> dict[str, Any] | None:
    if sig is None:
        return None
    intervals = [[int(a), int(b)] for a, b in sig.get("report_signal_intervals", [])]
    return {
        "present": bool(sig.get("present")),
        "matched_rule_ids": sorted(str(r) for r in sig.get("matched_rule_ids", [])),
        "window_start": int(sig["window_start"]) if sig.get("window_start") is not None else None,
        "window_end": int(sig["window_end"]) if sig.get("window_end") is not None else None,
        "report_signal_intervals": intervals,
        "max_repeat_count": int(sig["max_repeat_count"]) if sig.get("max_repeat_count") is not None else None,
        "telomeric_bp": int(sig["max_telomere_bp"]) if sig.get("max_telomere_bp") is not None else None,
    }


def portable_evidence_refs(bindings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Project read-support bindings without paths, raw read sequences, or raw read IDs."""
    if not bindings:
        return []
    refs: list[dict[str, Any]] = []
    for row in bindings:
        mol = _molecule_id(row)
        refs.append(
            {
                "input_sha256": row.get("input_sha256"),
                "platform": row.get("platform"),
                "conversion": row.get("conversion"),
                "record_index": int(row["record_index"]) if row.get("record_index") is not None else None,
                "molecule_group_sha256": hashlib.sha256(mol.encode("utf-8")).hexdigest() if mol else None,
            }
        )
    refs.sort(
        key=lambda r: (
            r["input_sha256"] or "",
            r["platform"] or "",
            r["conversion"] or "",
            -1 if r["record_index"] is None else r["record_index"],
            r["molecule_group_sha256"] or "",
        )
    )
    return refs


def portable_recipe(recipe: dict[str, Any] | None) -> dict[str, Any]:
    """Allowlisted portable recipe projection (no filesystem paths or command lines)."""
    if not isinstance(recipe, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("recipe", "runtime_sha256", "mapper_policy"):
        if key in recipe and recipe[key] is not None:
            out[key] = recipe[key]
    if isinstance(recipe.get("conversions"), dict):
        out["conversions"] = {str(k): str(v) for k, v in sorted(recipe["conversions"].items())}
    return out


def portable_rules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [
        {
            "rule_id": str(r["rule_id"]),
            "motif": str(r["motif"]),
            "chromosome_min_repeat": int(r["chromosome_min_repeat"]),
        }
        for r in rules
    ]
    normalized.sort(key=lambda r: (r["rule_id"], r["motif"]))
    return normalized


def build_portable_tel_artifacts(
    *,
    key: str,
    tool: str,
    batch: str,
    attempt: str,
    lineage: dict[str, Any],
    parent_genome: Genome,
    decisions: dict[str, dict[str, Any]],
    additions_desc: dict[str, dict[str, Any]],
    rules: list[dict[str, Any]],
    recipe: dict[str, Any],
    native_status: str,
    server_provenance_sha256: str,
    output_fasta_sha256: str,
    patch_fasta_sha256: str | None,
    anchor_certificate: dict[str, Any] | None,
) -> dict[str, Any]:
    """Construct portable version_object, candidate_rows, and anchor_certificate."""
    canon_tool = canonical_tool("tel", tool, allow_alias=True)
    clean_rules = portable_rules(rules)
    rule_set_sha = canonical_sha256(clean_rules)
    clean_recipe = portable_recipe(recipe)
    recipe_sha = canonical_sha256(clean_recipe)
    parent_metrics_sha = canonical_sha256(lineage.get("parent_metrics") or {})

    additions_list: list[dict[str, Any]] = []
    for chrom in parent_genome.records:
        for side in ("L", "R"):
            end_key = f"{chrom}.{side}"
            if end_key not in additions_desc:
                continue
            rec = additions_desc[end_key]
            if not patch_fasta_sha256:
                raise ValueError("accepted telomere addition lacks patch FASTA digest")
            additions_list.append(
                {
                    "chrom": chrom,
                    "side": side,
                    "operation": "prepend_tel" if side == "L" else "append_tel",
                    "record_id": rec["id"],
                    "length": int(rec["length"]),
                    "dna_sha256": rec["sha256"],
                    "fasta_object_sha256": patch_fasta_sha256,
                }
            )

    rows: list[dict[str, Any]] = []
    for chrom, (_, n, _) in parent_genome.records.items():
        for side in ("L", "R"):
            end_key = f"{chrom}.{side}"
            d = decisions.get(end_key, {})
            before = sanitize_signal(d.get("before"))
            after = sanitize_signal(d.get("after"))
            proposal = sanitize_signal(d.get("proposal_signal"))
            support = d.get("evidence") or []
            accepted_bp = int(d.get("accepted_delta_bp", 0))
            native_bp = int(d.get("native_delta_bp", 0))
            trim_bp = int(d.get("trim_bp", 0))
            decision = str(d.get("decision", "unchanged"))
            reason = str(d.get("reason", "no_candidate"))
            target = bool(d.get("target", False))
            add_entry = None
            if end_key in additions_desc:
                rec = additions_desc[end_key]
                add_entry = {
                    "operation": "prepend_tel" if side == "L" else "append_tel",
                    "record_id": rec["id"],
                    "length": int(rec["length"]),
                    "dna_sha256": rec["sha256"],
                    "fasta_object_sha256": patch_fasta_sha256,
                }
            eligible = bool(
                target
                and decision == "accepted"
                and reason == "verified_terminal_addition"
                and accepted_bp > 0
                and add_entry is not None
                and add_entry["length"] == accepted_bp
                and before is not None
                and not before["present"]
                and after is not None
                and after["present"]
            )
            rows.append(
                {
                    "chrom": chrom,
                    "side": side,
                    "target": target,
                    "eligible": eligible,
                    "decision": decision,
                    "reason": reason,
                    "native_status": str(native_status),
                    "native_delta_bp": native_bp,
                    "trim_bp": trim_bp,
                    "accepted_delta_bp": accepted_bp,
                    "original_length": n,
                    "result_length": n + accepted_bp,
                    "before": before,
                    "after": after,
                    "proposal_signal": proposal,
                    "support_tier": d.get("support_tier"),
                    "distinct_molecules": molecule_count(support) if support else None,
                    "evidence_refs": portable_evidence_refs(support),
                    "addition": add_entry,
                }
            )

    version_object = {
        "schema": VERSION_SCHEMA,
        "schema_version": 1,
        "family": "tel",
        "tool": canon_tool,
        "original_key": key,
        "batch": batch,
        "attempt": attempt,
        "parent": {
            "parent_id": lineage["parent_id"],
            "parent_tx": lineage["parent_tx"],
            "path_file_sha256": lineage["path_sha256"],
            "assembly_file_sha256": lineage["assembly_sha256"],
            "provenance_sha256": lineage["provenance_sha256"],
            "lgz_sha256": lineage["lgz_sha256"],
            "parent_metrics_sha256": parent_metrics_sha,
        },
        "admission_version": ADMISSION_VERSION,
        "rule_set_sha256": rule_set_sha,
        "rules": clean_rules,
        "recipe": clean_recipe,
        "recipe_sha256": recipe_sha,
        "server_provenance_sha256": server_provenance_sha256,
        "output_fasta_sha256": output_fasta_sha256,
        "status": "extended" if additions_list else "unchanged_from_parent",
        "accepted_edits": len(additions_list),
        "additions": additions_list,
    }

    candidate_rows = {
        "schema": CANDIDATE_ROWS_SCHEMA,
        "schema_version": 1,
        "family": "tel",
        "tool": canon_tool,
        "original_key": key,
        "batch": batch,
        "attempt": attempt,
        "rule_set_sha256": rule_set_sha,
        "rows": rows,
    }

    return {
        "version_object": version_object,
        "candidate_rows": candidate_rows,
        "anchor_certificate": anchor_certificate,
    }


def validate_tel_patch_fasta(path: Path, expected_records: dict[str, tuple[int, str]], expected_sha: str) -> None:
    """Stream-validate an accepted Tel extension FASTA: exact records, length, alphabet, DNA SHA."""
    if path.is_symlink() or not path.is_file() or sha256_file(path) != expected_sha:
        raise ValueError(f"telomere patch FASTA missing or digest mismatch: {path}")
    seen: dict[str, tuple[int, str]] = {}
    name: str | None = None
    length = 0
    seq_hash = hashlib.sha256()
    at_start = True
    with path.open("rb") as stream:
        while chunk := stream.readline(1024 * 1024):
            if at_start and chunk.startswith(b">"):
                if not chunk.endswith(b"\n"):
                    raise ValueError("invalid telomere patch FASTA header")
                if name is not None:
                    seen[name] = (length, seq_hash.hexdigest())
                name = chunk[1:].strip().decode("utf-8")
                if not name or name in seen:
                    raise ValueError("empty or duplicate telomere patch FASTA record")
                length = 0
                seq_hash = hashlib.sha256()
            elif name is None:
                raise ValueError("sequence before header in telomere patch FASTA")
            else:
                bases = chunk.rstrip(b"\r\n")
                if bases and not DNA_RE.fullmatch(bases.upper()):
                    raise ValueError("invalid bases in telomere patch FASTA")
                length += len(bases)
                # Note: materialize() hashes exact bytes of seq written to patches.fa.
                seq_hash.update(bases)
            at_start = chunk.endswith(b"\n")
    if name is not None:
        seen[name] = (length, seq_hash.hexdigest())
    if seen != expected_records:
        raise ValueError("telomere patch FASTA records disagree with declared additions")


def build_tel_version_descriptor(
    version_object: dict[str, Any],
    version_object_sha: str,
    anchor_certificate_sha: str,
    candidate_rows_sha: str,
) -> tuple[str, dict[str, Any]]:
    """Build the descriptor entry for D['tel_versions'] and return (version_sha, entry)."""
    accepted_objs = sorted({a["fasta_object_sha256"] for a in version_object["additions"]})
    entry = {
        "family": "tel",
        "tool": version_object["tool"],
        "original_key": version_object["original_key"],
        "batch": version_object["batch"],
        "attempt": version_object["attempt"],
        "parent": {
            "parent_id": version_object["parent"]["parent_id"],
            "parent_tx": version_object["parent"]["parent_tx"],
            "path_file_sha256": version_object["parent"]["path_file_sha256"],
            "assembly_file_sha256": version_object["parent"]["assembly_file_sha256"],
            "provenance_sha256": version_object["parent"]["provenance_sha256"],
            "lgz_sha256": version_object["parent"]["lgz_sha256"],
        },
        "admission_version": version_object["admission_version"],
        "rule_set_sha256": version_object["rule_set_sha256"],
        "recipe_sha256": version_object["recipe_sha256"],
        "server_provenance_sha256": version_object["server_provenance_sha256"],
        "output_fasta_sha256": version_object["output_fasta_sha256"],
        "status": version_object["status"],
        "accepted_edits": version_object["accepted_edits"],
        "version_object": version_object_sha,
        "anchor_certificate": anchor_certificate_sha,
        "candidate_rows": candidate_rows_sha,
        "accepted_sequence_objects": accepted_objs,
    }
    return canonical_sha256(entry), entry


def convert_v1_tel_collection(root: Path, collection_zip: Path) -> dict[str, Any]:
    """Verify a historical v1 .telomere.<batch>.zip and project it into v2 Tel artifacts.

    Binds the verified v1 archive to the workspace's exact committed parent path so it
    can feed the standard v2 supplement writer without relabeling unverified JSON.
    """
    from lgz_step3 import load_locked_telomere_rules
    from telomere_delivery import verify as verify_v1
    from workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES

    layout = WorkspaceLayout.detect(Path(root).resolve())
    manifest = verify_v1(collection_zip)
    lineage = manifest["parent"]
    parent_id = lineage["parent_id"]
    parent_dir = (
        layout.path("05_final/00_lgz")
        if parent_id == "lgz"
        else layout.path(f"05_final/{TOOL_DIRECTORIES[parent_id]}")
    )
    if (
        sha256_file(parent_dir / "assembly.fa") != lineage["assembly_sha256"]
        or sha256_file(parent_dir / "final_path.json") != lineage["path_sha256"]
        or sha256_file(parent_dir / "provenance.json") != lineage["provenance_sha256"]
    ):
        raise ValueError("historical v1 telomere collection does not match workspace parent")
    rules = load_locked_telomere_rules(layout.root)
    converted: dict[str, dict[str, Any]] = {}
    with zipfile.ZipFile(collection_zip) as archive, tempfile.TemporaryDirectory() as tmp:
        temp = Path(tmp)
        comparison = json.loads(archive.read("report/comparison.json"))
        batch = comparison["batch"]
        with Genome(parent_dir / "assembly.fa", temp) as parent_genome:
            anchor_cert = certify_parent_anchors(parent_dir, parent_genome, lineage)
            if anchor_cert is None:
                raise ValueError("workspace parent lacks verifiable final_path.json anchors")
            for key, variant in manifest["variants"].items():
                raw_tool = key.rsplit("-", 1)[1]
                tool = canonical_tool("tel", raw_tool, allow_alias=True)
                prov_bytes = archive.read(f"variants/{key}/provenance.json")
                prov = json.loads(prov_bytes)
                path_data = json.loads(archive.read(f"variants/{key}/final_path.json"))
                patch_sha = variant.get("patch_sha256")
                patch_bytes = archive.read("objects/" + patch_sha) if patch_sha else None
                artifacts = build_portable_tel_artifacts(
                    key=key,
                    tool=tool,
                    batch=batch,
                    attempt=prov["attempt"],
                    lineage=lineage,
                    parent_genome=parent_genome,
                    decisions=prov["ends"],
                    additions_desc=path_data["additions"],
                    rules=rules,
                    recipe=prov.get("recipe") or {},
                    native_status=comparison["tools"].get(tool, {}).get("native_status", "completed"),
                    server_provenance_sha256=hashlib.sha256(prov_bytes).hexdigest(),
                    output_fasta_sha256=variant["assembly_sha256"],
                    patch_fasta_sha256=patch_sha,
                    anchor_certificate=anchor_cert,
                )
                converted[key] = {
                    **artifacts,
                    "patch_fasta_sha256": patch_sha,
                    "patch_fasta_bytes": patch_bytes,
                }
    return {"batch": batch, "parent": lineage, "variants": converted}
