from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Mapping

try:
    from runtime_verification import FAST_STAT_MIN_BYTES, strict_verify
except ModuleNotFoundError:
    from ..runtime_verification import FAST_STAT_MIN_BYTES, strict_verify

from .common import *
from .stage_schema import *
from .source_store import open_sources

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _link_or_copy(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> str | os.PathLike[str]:
    """Hardlink regular files when possible; fall back to copy2 on symlinks or OSError."""
    try:
        st = os.lstat(src)
    except OSError:
        return shutil.copy2(src, dst)
    if stat.S_ISREG(st.st_mode):
        try:
            os.link(src, dst)
            return dst
        except OSError:
            pass
    return shutil.copy2(src, dst)


def copytree_hardlink(src: Path | str, dst: Path | str) -> Path:
    """Copy a directory tree using hardlinks for regular files, falling back to copy2."""
    return Path(shutil.copytree(src, dst, copy_function=_link_or_copy))


def read_cache_output_hashes(cache_dir: Path | str) -> dict[str, str]:
    """Read validated 64-hex output_hashes from cache_dir/cache.json; return {} if unavailable."""
    checkpoint_path = Path(cache_dir) / "cache.json"
    if not checkpoint_path.is_file():
        return {}
    try:
        payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    raw_hashes = payload.get("output_hashes")
    if not isinstance(raw_hashes, dict):
        return {}
    return {
        key: value
        for key, value in raw_hashes.items()
        if isinstance(key, str) and isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value)
    }


def cached_or_sha256(path: Path | str, output_hashes: Mapping[str, str], name: str) -> str:
    """Reuse a verified cache.json output hash unless CGAT_STRICT_VERIFY=1 or missing."""
    file_path = Path(path)
    if not strict_verify():
        digest = output_hashes.get(name)
        if isinstance(digest, str) and _SHA256_HEX_RE.fullmatch(digest) and file_path.is_file():
            return digest
    return sha256_file(file_path)


def _parse_fai_record_names(fasta_path: Path, fai_path: Path) -> set[str] | None:
    try:
        ref_st = fasta_path.stat()
        fai_st = fai_path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(fai_st.st_mode) or fai_st.st_mtime_ns < ref_st.st_mtime_ns:
        return None
    names: set[str] = set()
    try:
        with fai_path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                fields = line.split("\t")
                if len(fields) < 2:
                    return None
                name = fields[0]
                if not name or any(ch.isspace() for ch in name) or name in names:
                    return None
                try:
                    length = int(fields[1])
                except ValueError:
                    return None
                if length <= 0:
                    return None
                names.add(name)
    except (OSError, UnicodeError):
        return None
    return names or None


def fasta_record_names(fasta_path: Path | str, fai_path: Path | str | None = None) -> set[str]:
    """Return FASTA sequence names via fresh .fai in O(1), falling back to a streaming header scan."""
    fasta_path = Path(fasta_path)
    if not fasta_path.is_file():
        fail(f"FASTA is missing: {fasta_path}")
    candidates: list[Path] = []
    if fai_path is not None:
        candidates.append(Path(fai_path))
    default_fai = fasta_path.with_name(fasta_path.name + ".fai")
    if default_fai not in candidates:
        candidates.append(default_fai)
    for candidate in candidates:
        names = _parse_fai_record_names(fasta_path, candidate)
        if names is not None:
            return names
    seen: set[str] = set()
    has_header = False
    with fasta_path.open("rb") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(b">"):
                parts = line[1:].split()
                name = parts[0].decode("utf-8") if parts else ""
                if not name or name in seen:
                    fail(f"empty or duplicate FASTA ID at {fasta_path}:{line_number}: {name!r}")
                seen.add(name)
                has_header = True
            elif not has_header:
                fail(f"sequence appears before FASTA header at {fasta_path}:{line_number}")
    if not seen:
        fail(f"FASTA has no records: {fasta_path}")
    return seen

def read_single(path: Path, header: list[str] | None = None) -> dict[str, str]:
    rows = read_tsv(path, header)
    if len(rows) != 1:
        fail(f"{path} must contain exactly one row")
    return rows[0]

def read_fasta_allow_empty(path: Path) -> list[tuple[str, str]]:
    if not path.is_file():
        fail(f"FASTA is missing: {path}")
    if path.stat().st_size == 0:
        return []
    return read_fasta(path)

def write_jsonl(path: Path, rows: Iterable[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")

def atomic_write_tsv(path: Path, fields: list[str], rows: Iterable[dict[str, object]]) -> None:
    temporary = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    write_tsv(temporary, fields, rows)
    os.replace(temporary, path)

def atomic_write_jsonl(path: Path, rows: Iterable[dict[str, object]]) -> None:
    temporary = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    write_jsonl(temporary, rows)
    os.replace(temporary, path)


def atomic_write_json(path: Path, value: object, *, pretty: bool = False) -> None:
    temporary = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    temporary.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("w", encoding="utf-8", newline="") as out:
        json.dump(value, out, ensure_ascii=not pretty, indent=2 if pretty else None,
                  sort_keys=True, separators=None if pretty else (",", ":"))
        out.write("\n")
    os.replace(temporary, path)


def json_hash(value: object) -> str:
    return sha256_bytes(canonical_json(value).encode("utf-8"))

def source_catalog(server_dir: Path):
    datasets = read_tsv(
        workspace_join(server_dir, "metadata/datasets.tsv"),
        [
            "dataset_name",
            "assembler",
            "assembler_version",
            "fasta_relpath",
            "fai_relpath",
            "self_alignment_available",
        ],
    )
    # Use lazy indexed FASTA access across Mode A, Mode B, and Mode C
    # (honoring CGAT_EAGER_SOURCE_CATALOG=1 as an explicit fallback).
    sources = open_sources(
        ((d["dataset_name"], workspace_join(server_dir, d["fasta_relpath"]),
          workspace_join(server_dir, d["fai_relpath"]) if d["fai_relpath"] else None) for d in datasets),
        eager=False,
    )
    locator_keys = {
        (row["dataset_name"], row["seq_name"])
        for row in read_tsv(
            workspace_join(server_dir, "metadata/source_seq_locator.tsv"),
            ["dataset_name", "seq_name", "fasta_relpath"],
        )
    }
    if locator_keys != set(sources):
        fail("source_seq_locator.tsv does not match the initial source catalog")
    return sources


def load_assignment_policy(root, frozen, stage, sources):
    from .donor_assignment_policy import (
        AssignmentPolicy, LocusAssignmentPolicy, LocusEvidence, SNAPSHOT, SCOPE_POLICY, locality_snapshot,
        policy_class, snapshot,
    )
    from .stage_metadata import published_stage_row

    recipe = read_single(workspace_join(root, "metadata/grt_recipe.tsv"))

    def checkpoint(name):
        row = published_stage_row(root, name, recipe["donor_set_id"])
        return json.loads(workspace_join(root, row["checkpoint_relpath"]).read_bytes())

    prepare = checkpoint("donor_freeze")["fingerprint_payload"]
    binding = prepare.get("assignment_policy")
    lengths = {(r["source"]["dataset"], r["source"]["contig"]): r["length"] for r in frozen["sources"]}
    rows = read_tsv(workspace_join(root, "metadata/chr_assignments.tsv"), CHR_ASSIGNMENT_FIELDS)
    if binding is None:
        # Historical prepare bound the raw TSV rather than a scoped digest.
        # Later dataset additions may append unrelated rows, never rewrite the
        # original assignment input. Missing provenance is not an empty profile.
        raw = workspace_join(root, "metadata/chr_assignments.tsv")
        expected = next(
            (r["sha256"] for r in prepare["inputs"] if workspace_join(root, r["path"]) == raw), None
        )
        initial = {ds.encode() for ds, q in lengths}
        with raw.open("rb") as stream:
            scoped = stream.readline() + b"".join(
                line for line in stream if line.partition(b"\t")[0] in initial
            )
        if sha256_bytes(scoped) != expected:
            fail("original prepare assignment input cannot be verified")
        ref_row = read_single(workspace_join(root, "metadata/reference.tsv"))
        ref_path = workspace_join(root, ref_row["fasta_relpath"])
        fai_rel = ref_row.get("fai_relpath") or ""
        axes = fasta_record_names(ref_path, workspace_join(root, fai_rel) if fai_rel else None)
    else:
        axes = binding["axes"]
    cls = policy_class(binding)
    pins = prepare.get("locality_policy") or {}
    scoped = pins.get("donor_scope_policy") == SCOPE_POLICY
    doc = snapshot(rows, lengths, axes)
    policy = cls(doc, None) if cls is LocusAssignmentPolicy else cls(doc)
    policy.locality_threads = None
    loader = None
    if cls is LocusAssignmentPolicy or scoped:
        loader = _locality_loader(root, stage, prepare, lengths, axes, frozen, checkpoint, policy=policy)
    policy.locality_loader = loader
    if scoped:
        from .repair_mummer import donor_scope_mode

        policy.scope = None if donor_scope_mode() == "global" else SCOPE_POLICY
    if binding is not None and {**policy.binding, "axes": sorted(policy.axes)} != binding:
        fail("initial recipe chromosome assignments differ from prepare")
    path = workspace_join(root, SNAPSHOT)
    if (
        stage != "step1"
        or path.exists()
        or workspace_join(root, "grt/checkpoints/step1.json").is_file()
        and binding is not None
    ):
        if not path.is_file() or path.read_bytes() != policy.payload:
            fail("missing or altered Step1 assignment snapshot")
    if stage != "step1":
        from .contract.errors import ContractError
        from .contract.step1_ledger import validate_step1_ledger, validate_step2_receipt
        cp = checkpoint("step1")
        try:
            validate_step1_ledger(root, cp, required=True)
            if stage == "step3":
                validate_step2_receipt(root, checkpoint("step2"))
        except ContractError as exc:
            fail(str(exc))
        if (
            cp["fingerprint_payload"].get("assignment_policy") != policy.binding
            or cp["output_hashes"].get(path.relative_to(root).as_posix(), cp["output_hashes"].get(SNAPSHOT))
            != policy.digest
        ):
            fail("Step1 assignment authority differs from prepare")
    policy.prepare = prepare
    policy.input_identity = json_hash([prepare["inputs"], prepare.get("repair_matrix_manifest_sha256")])
    policy.locus = LocusEvidence(root, sources, prepare["inputs"])
    policy.locus.receipt_v2 = cls is LocusAssignmentPolicy
    return policy


def _locality_loader(root, stage, prepare, lengths, axes, frozen, checkpoint, *, policy=None):
    """Step1 recomputes from hash-bound PAFs; later stages read Step1's bound snapshot."""
    from .donor_assignment_policy import locality_snapshot

    def load():
        from .reference_locality import LocalityError, ReferenceLocality, workspace_locality

        if stage == "step1":
            cuts = {(r["source"]["dataset"], r["source"]["contig"]): [tuple(e) for e in r["forbidden_edges"]]
                    for r in frozen["sources"] if r.get("forbidden_edges")}
            threads = getattr(policy, "locality_threads", None) if policy is not None else None
            return workspace_locality(root, lengths, list(axes), prepare["inputs"], cuts=cuts, threads=threads)
        logical = locality_snapshot("step1")
        path = workspace_join(root, logical)
        cp = checkpoint("step1")
        expected = cp["output_hashes"].get(path.relative_to(root).as_posix(), cp["output_hashes"].get(logical))
        if not path.is_file() or expected is None or sha256_file(path) != expected:
            fail("missing or altered Step1 reference locality snapshot")
        try:
            return ReferenceLocality.from_bytes(path.read_bytes())
        except (ValueError, LocalityError) as exc:
            fail(f"invalid Step1 reference locality snapshot: {exc}")

    return load


def locality_identity(policy):
    """Fingerprint section for the locality/pool; absent (None) for every v1 workspace."""
    if policy is None or not getattr(policy, "locality_active", False):
        return None
    from .reference_locality import KERNEL

    return {"kernel": KERNEL, "donor_policy": policy.name, "donor_scope": policy.scope or "global"}


STEP1_BACKLINK_VERSION = 2
DOVETAIL_COMPETITION = "frozen_source_competition_v6"
STAGE0_BEFORE_MUMMER = "before_mummer_v1"


def stage0_mode():
    value = os.environ.get("GPM_LGZ_STAGE0_DOVETAIL", "1")
    if value not in ("0", "1"):
        raise ValueError("GPM_LGZ_STAGE0_DOVETAIL must be 0 or 1")
    return STAGE0_BEFORE_MUMMER if value == "1" else "disabled"


def load_published_suppression(server_dir, donor_set_id, authorization, *, through):
    """Follow checkpoint-bound ledgers, not arbitrary witness files in a workspace."""
    from .stage_metadata import published_stage_row

    combined, digests = [], {}
    for stage in (("step1",) if through == "step1" else ("step1", "step2")):
        row = published_stage_row(server_dir, stage, donor_set_id)
        cp = json.loads(workspace_join(server_dir, row["checkpoint_relpath"]).read_bytes())
        masks, digest, _ = checkpoint_suppression(server_dir, stage, cp)
        combined.extend(masks)
        if digest is not None:
            digests[stage] = digest
    authorization.load_suppression(combined)
    # Keep the old fingerprint for legacy Step2-only packages.
    return suppression_digest(digests)


def checkpoint_suppression(server_dir, stage, cp):
    """Authenticate the mask and recover the original evidence dependencies for cache verification."""
    from .structural_support import DOVETAIL

    if stage == "step1" and cp["fingerprint_payload"].get("stage0_dovetail") != STAGE0_BEFORE_MUMMER:
        return [], None, {}  # legacy or explicitly disabled
    hashes = cp["output_hashes"]
    logical = f"grt/evidence/{stage}/suppressed_overlap_intervals.json"
    path = workspace_join(server_dir, logical)
    expected = hashes.get(logical, hashes.get(path.relative_to(server_dir).as_posix()))
    if not path.is_file() or sha256_file(path) != expected:
        fail("missing or altered repair suppressed overlap intervals")
    masks = json.loads(path.read_bytes())
    logname = f"grt/evidence/{stage}/events.jsonl"
    log = workspace_join(server_dir, logname)
    if sha256_file(log) != hashes.get(logname, hashes.get(log.relative_to(server_dir).as_posix())):
        fail("repair event ledger differs from checkpoint")
    derived = []
    pairs = defaultdict(set)
    for event in (json.loads(s) for s in log.read_text().splitlines() if s):
        if event.get("reason") != DOVETAIL:
            continue
        name = f"grt/evidence/{stage}/dovetail/{event['object_id']}/witness.json"
        witness = workspace_join(server_dir, name)
        h = sha256_file(witness)
        if (
            h != hashes.get(name, hashes.get(witness.relative_to(server_dir).as_posix()))
            or event["evidence_ids"] != [stable_id(f"ev-{stage}-dovetail", h)]
            or event["stage"] != stage or event["action"] != "correct_boundary"
            or event["status"] not in {"accepted", "superseded"}
        ):
            fail("repair suppressed overlap lacks applied witness")
        w = json.loads(witness.read_bytes())
        a, b = w["discarded"]
        right = w["right"]
        n = b - a
        if (
            (a, b)
            != (
                (right["source_start"] - 1, right["source_start"] - 1 + n)
                if right["orientation"] == "+"
                else (right["source_end"] - n, right["source_end"])
            )
            or not 2000 <= n <= 350000
            or n != w["right_span"]
            or event["edit"]["input_end"] - event["edit"]["input_start"] + 1 != 100 + n
        ):
            fail("suppression interval differs from removed source prefix")
        pairs[event["chr"], right["dataset_name"]].add(frozenset((w["left"]["contig_name"], right["contig_name"])))
        derived.append(
            dict(
                dataset=right["dataset_name"],
                contig=right["contig_name"],
                start=a,
                end=b,
                event_id=event["event_id"],
                witness_sha256=h,
            )
        )
    if masks != derived:
        fail("repair suppression mask differs from applied events")
    return masks, expected, pairs


def suppression_digest(digests):
    if not digests:
        return None
    return next(iter(digests.values())) if len(digests) == 1 else json_hash(digests)


def assignment_map(server_dir: Path) -> dict[tuple[str, str], set[str]]:
    assignments: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in read_tsv(
        workspace_join(server_dir, "metadata/chr_assignments.tsv"),
        CHR_ASSIGNMENT_FIELDS,
    ):
        assignments[(row["dataset_name"], row["seq_name"])].add(
            row["assigned_chr_name"]
        )
    return assignments

def sequence_from_segment(segment: dict[str, object], sources: dict[tuple[str, str], str]) -> str:
    if segment["segment_kind"] == "gap":
        return "N" * int(segment["length"])
    key = (str(segment["dataset_name"]), str(segment["contig_name"]))
    sequence = sources[key][int(segment["source_start"]) - 1 : int(segment["source_end"])]
    return sequence if segment["orientation"] == "+" else reverse_complement(sequence)

def load_q_paths(
    server_dir: Path,
    q_version: str,
    q_rows: list[dict[str, str]],
    sources: dict[tuple[str, str], str],
    *, record_map: dict[str, str] | None = None,
    verify_sequences: bool | None = None,
) -> tuple[list[str], dict[str, list[dict[str, object]]], dict[str, str]]:
    if record_map is None:
        record_map = dict(read_fasta(workspace_join(server_dir, f"grt/q/{q_version}.fa")))
    record_order = list(record_map)
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in q_rows:
        if row["q_version"] == q_version:
            grouped[row["chr"]].append(row)
    if set(grouped) != set(record_map):
        fail(f"q segment mapping does not cover every {q_version} record")
    total_bp = sum(len(seq) for seq in record_map.values())
    check_bases = (
        bool(verify_sequences)
        if verify_sequences is not None
        else (strict_verify() or total_bp < FAST_STAT_MIN_BYTES)
    )
    paths: dict[str, list[dict[str, object]]] = {}
    for chromosome in record_order:
        expected_start = 1
        segments: list[dict[str, object]] = []
        for row in sorted(grouped[chromosome], key=lambda value: int(value["q_start"])):
            start = int(row["q_start"])
            end = int(row["q_end"])
            if start != expected_start or end < start:
                fail(f"non-contiguous {q_version} mapping for {chromosome}")
            evidence_ids = json.loads(row["evidence_ids_json"])
            if not isinstance(evidence_ids, list):
                fail(f"invalid evidence list for q segment {row['segment_id']}")
            segment: dict[str, object] = {
                "segment_kind": row["segment_kind"],
                "length": end - start + 1,
                "dataset_name": row["dataset_name"],
                "contig_name": row["contig_name"],
                "source_start": int(row["source_start"]) if row["source_start"] else None,
                "source_end": int(row["source_end"]) if row["source_end"] else None,
                "orientation": row["orientation"],
                "source_card_key": row["source_card_key"],
                "evidence_ids": evidence_ids,
            }
            if segment["segment_kind"] == "source":
                key = (str(segment["dataset_name"]), str(segment["contig_name"]))
                src_start = segment["source_start"]
                src_end = segment["source_end"]
                if (
                    key not in sources
                    or src_start is None
                    or src_end is None
                    or not (1 <= src_start <= src_end <= len(sources[key]))
                    or (src_end - src_start + 1) != segment["length"]
                    or segment["orientation"] not in {"+", "-"}
                ):
                    fail(f"q segment {row['segment_id']} exceeds or mismatches source {q_version}:{chromosome}")
            elif segment["segment_kind"] != "gap":
                fail(f"unsupported q segment kind for {row['segment_id']}")
            if check_bases:
                expected = record_map[chromosome][start - 1 : end]
                if sequence_from_segment(segment, sources) != expected:
                    fail(f"q segment {row['segment_id']} does not reconstruct {q_version}:{chromosome}")
            segments.append(segment)
            expected_start = end + 1
        if expected_start != len(record_map[chromosome]) + 1:
            fail(f"q segment mapping ends early for {q_version}:{chromosome}")
        paths[chromosome] = segments
    return record_order, paths, record_map

def slice_segment(segment: dict[str, object], left: int, right: int) -> dict[str, object]:
    length = int(segment["length"])
    if left < 0 or right > length or left >= right:
        fail("invalid q segment slice")
    result = dict(segment)
    result["evidence_ids"] = list(segment["evidence_ids"])
    result["length"] = right - left
    if segment["segment_kind"] == "source":
        if segment["orientation"] == "+":
            result["source_start"] = int(segment["source_start"]) + left
            result["source_end"] = int(segment["source_start"]) + right - 1
        else:
            result["source_start"] = int(segment["source_end"]) - right + 1
            result["source_end"] = int(segment["source_end"]) - left
    return result

def slice_path(path: list[dict[str, object]], start: int, end: int) -> list[dict[str, object]]:
    if start < 0 or end < start:
        fail("invalid q path interval")
    result: list[dict[str, object]] = []
    cursor = 0
    for segment in path:
        segment_end = cursor + int(segment["length"])
        overlap_start = max(start, cursor)
        overlap_end = min(end, segment_end)
        if overlap_start < overlap_end:
            result.append(slice_segment(segment, overlap_start - cursor, overlap_end - cursor))
        cursor = segment_end
    if end > cursor:
        fail("q path slice exceeds chromosome")
    return result

def removed_sources(path, start, end):
    """Include source-backed Ns; gap origin tags belong only to the working path."""
    parts = [s for s in slice_path(path, start, end) if s['segment_kind'] == 'source']
    for part in parts:
        part.pop('origin_object_ids', None)
    return parts


def path_sequence(path: list[dict[str, object]], sources: dict[tuple[str, str], str]) -> str:
    return "".join(sequence_from_segment(segment, sources) for segment in path)

def q_rows_for_paths(
    q_version: str,
    chromosome_order: list[str],
    paths: dict[str, list[dict[str, object]]],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for chromosome in chromosome_order:
        position = 1
        for index, segment in enumerate(paths[chromosome], start=1):
            length = int(segment["length"])
            identity = {
                "q_version": q_version,
                "chr": chromosome,
                "index": index,
                "kind": segment["segment_kind"],
                "length": length,
                "dataset": segment["dataset_name"],
                "contig": segment["contig_name"],
                "source_start": segment["source_start"],
                "source_end": segment["source_end"],
                "orientation": segment["orientation"],
                "evidence": segment["evidence_ids"],
            }
            rows.append(
                {
                    "q_version": q_version,
                    "chr": chromosome,
                    "segment_id": stable_id(f"{q_version}-segment", identity, 20),
                    "segment_kind": segment["segment_kind"],
                    "q_start": position,
                    "q_end": position + length - 1,
                    "dataset_name": segment["dataset_name"],
                    "contig_name": segment["contig_name"],
                    "source_start": "" if segment["source_start"] is None else segment["source_start"],
                    "source_end": "" if segment["source_end"] is None else segment["source_end"],
                    "orientation": segment["orientation"],
                    "source_card_key": segment["source_card_key"],
                    "evidence_ids_json": canonical_json(segment["evidence_ids"]),
                }
            )
            position += length
    return rows

def gap_objects(chromosome: str, q_version: str, sequence: str) -> list[dict[str, object]]:
    objects: list[dict[str, object]] = []
    for index, (start0, end0) in enumerate(iter_n_runs(sequence), start=1):
        identity = {
            "q_version": q_version,
            "chr": chromosome,
            "index": index,
            "start": start0 + 1,
            "end": end0,
            "sequence_sha256": sha256_ascii(sequence[start0:end0]),
        }
        objects.append(
            {
                "chr": chromosome,
                "object_id": stable_id("gap", identity, 20),
                "start0": start0,
                "end0": end0,
                "index": index,
            }
        )
    return objects


ALTERNATIVES = 'lgz_refill_alternatives_v1'


class AlternativeWriter:
    """Independent, seekable compressed frames; intern JSON within bounded blocks."""
    def __init__(self, directory):
        self.directory = directory
        self.index = []

    def __enter__(self):
        self.out = (self.directory / 'alternatives.bin').open('wb')
        return self

    def begin(self, obj, event, count, public):
        self.entry = dict(object_id=obj, event_id=event, count=count, public=public, frames=[])
        self.index.append(self.entry)
        self.pool, self.rows = {}, []

    def intern(self, value):
        return self.pool.setdefault(canonical_json(value), len(self.pool))

    def add(self, candidate, evidence):
        c = dict(candidate)
        c.pop('_fill_slice', None)
        params = json.loads(evidence['parameters_json'])
        for key in ('assignment_decision', 'source_interval_authorization'):
            if key in c:
                if params.pop(key) != c[key]:
                    fail('inconsistent refill authorization')
                c[key] = self.intern(c[key])
        for key in ('paf_lines', 'anchor_source_interval'):
            del params[key]
        template = {k: v for k, v in evidence.items() if k not in (
            'parameters_json', 'source_dataset', 'source_contig', 'source_start', 'source_end',
            'orientation', 'evidence_id', 'status')}
        self.rows.append([c, self.intern(template), self.intern(params)])
        if len(self.rows) >= 256:
            self.flush()

    def flush(self):
        import zlib
        if self.rows:
            raw = canonical_json([list(self.pool), self.rows]).encode()
            block = zlib.compress(raw, 3)
            self.entry['frames'].append([self.out.tell(), len(block), len(self.rows)])
            self.out.write(block)
            self.pool, self.rows = {}, []

    def end(self):
        self.flush()
        if sum(n for _, _, n in self.entry['frames']) + 1 != self.entry['count']:
            fail('incomplete refill fan-out')

    def __exit__(self, exc_type, *_):
        self.out.close()
        if exc_type is None:
            atomic_write_json(self.directory / 'alternatives.json', dict(
                schema=ALTERNATIVES, sha256=sha256_file(Path(self.out.name)), gaps=self.index))


class RefillArchive:
    """Validate the index and file once, including complete contiguous frame coverage."""
    def __init__(self, directory):
        self.path = directory / 'alternatives.bin'
        manifest = json.loads((directory / 'alternatives.json').read_bytes())
        if manifest['schema'] != ALTERNATIVES or manifest['sha256'] != sha256_file(self.path):
            raise ValueError('invalid refill sidecar seal')
        offset = 0
        self.gaps = {}
        for gap in manifest['gaps']:
            count = 1
            for start, length, n in gap['frames']:
                if start != offset or length < 1 or not 1 <= n <= 256:
                    raise ValueError('invalid refill frame index')
                offset += length
                count += n
            if count != gap['count'] or gap['object_id'] in self.gaps:
                raise ValueError('incomplete or duplicate refill alternatives')
            self.gaps[gap['object_id']] = gap
        if offset != self.path.stat().st_size:
            raise ValueError('unindexed refill bytes')

    def read(self, obj):
        import zlib
        gap = self.gaps[obj]
        with self.path.open('rb') as stream:
            for start, length, n in gap['frames']:
                stream.seek(start)
                values, rows = json.loads(zlib.decompress(stream.read(length)))
                if len(rows) != n:
                    raise ValueError('invalid refill frame count')
                for c, template, params in rows:
                    if c['object_id'] != gap['object_id'] or c['outcome'] not in ('rejected', 'conflicted'):
                        raise ValueError('unexpected refill alternative')
                    p = json.loads(values[params])
                    for key in ('assignment_decision', 'source_interval_authorization'):
                        if key in c:
                            c[key] = p[key] = json.loads(values[c[key]])
                    p.update(anchor_source_interval=c['anchor_source_interval'], paf_lines=[c['left_line'], c['right_line']])
                    evidence = json.loads(values[template])
                    source = {k: c[k] for k in ('source_dataset', 'source_contig', 'source_start', 'source_end')}
                    evidence.update(source, evidence_id=c['evidence_id'], orientation=c['orientation'],
                                    status=c['outcome'], parameters_json=canonical_json(p))
                    common = dict(source, stage='step2', member_id=c['member_id'], donor_set_id=evidence['donor_set_id'],
                                  event_id=gap['event_id'], final_path_segment_id='')
                    key = ['step2', c['candidate_id']]
                    usage = [dict(common, usage_id=stable_id('usage-candidate', key, 22),
                                  status='candidate', reason='passed_pair_validation'),
                             dict(common, usage_id=stable_id('usage-outcome', key, 22),
                                  status=c['outcome'], reason=c['reason'])]
                    yield c, evidence, usage


def iter_alternatives(directory, *, object_id=None):
    """Expand omitted rows in legacy candidate order, with exact per-event usage links."""
    archive = RefillArchive(directory)
    for obj in archive.gaps if object_id is None else [object_id]:
        yield from archive.read(obj)


RECONCILED_SCHEMA = 'lgz_post_step2_reconciliation_v1'
BASELINE_FILES = ('grt_events.jsonl', 'grt_evidence_registry.tsv', 'grt_donor_usage.tsv')


def seal_reconciled_baseline(root):
    """Seal after Step1/round reconciliation, never the pre-reconciliation stage results."""
    from .stage_cache import write_stage_stamps
    checkpoint = workspace_join(root, 'grt/checkpoints/step2.json')
    cp = json.loads(checkpoint.read_bytes())
    directory = workspace_join(root, 'grt/evidence/step2/reconciled')
    directory.mkdir(exist_ok=True)
    hashes = {}
    for name in BASELINE_FILES:
        source = workspace_join(root, 'metadata', name)
        temp = directory / ('.' + name)
        shutil.copyfile(source, temp)  # no shared inode with mutable public metadata
        hashes[name] = sha256_file(temp)
        os.replace(temp, directory / name)
    cp['reconciled'] = dict(schema=RECONCILED_SCHEMA, hashes=hashes,
                            step1=sha256_file(workspace_join(root, 'grt/checkpoints/step1.json')))
    atomic_write_json(checkpoint, cp)
    write_stage_stamps(root, 'step2', checkpoint, sorted(cp['output_hashes']), hasher=sha256_file)
    return sha256_file(checkpoint)


def reconciled_baseline(root):
    status = workspace_join(root, 'metadata/grt_stage_status.tsv')
    rows = {r['stage']: r for r in iter_tsv(status, STAGE_FIELDS)}
    step = rows['step2']
    checkpoint = workspace_join(root, 'grt/checkpoints/step2.json')
    if sha256_file(checkpoint) != step['checkpoint_sha256']:
        fail('unsealed Step2 checkpoint')
    cp = json.loads(checkpoint.read_bytes())
    seal = cp.get('reconciled', {})
    if (seal.get('schema') != RECONCILED_SCHEMA or set(seal.get('hashes', {})) != set(BASELINE_FILES)
            or seal['step1'] != rows['step1']['checkpoint_sha256']
            or seal['step1'] != sha256_file(workspace_join(root, 'grt/checkpoints/step1.json'))):
        fail('missing or stale post-reconciliation baseline; rerun Step2')
    directory = workspace_join(root, 'grt/evidence/step2/reconciled')
    for name, digest in seal['hashes'].items():
        if sha256_file(directory / name) != digest:
            fail(f'changed post-reconciliation baseline: {name}')
    return directory, json_hash([step['checkpoint_sha256'], seal])


def read_events(path):
    with path.open(encoding='utf-8') as stream:
        return [json.loads(line) for line in stream if line.strip()]
