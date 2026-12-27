"""Automatic certified Q0 cross-chromosome chimera discovery and read-verified assay.

Implements a three-stage, conservative pipeline that emits hash-bound breakpoint
certificates conforming to ``q0_breakpoints.SCHEMA`` (``lgz_q0_reviewed_breakpoints_v1``):

1. **Stage 1 (PAF-only candidate discovery)**: Reuses ``merge_collinear_blocks()``
   and ``_trusted_hit()`` from ``q0_backbone_prepare`` to locate contigs with
   ``>= 2`` high-identity collinear chromosome arms (each ``>= min_arm_bp`` and
   within ``FOREIGN_ID_DROP_MAX`` of the contig's primary arm identity) meeting
   within the ``<= 10_000 bp`` bracket gate with exact ``seen_edges`` PAF
   coordinates and valid ``cg:Z:`` support for clipping. Dispersed/lower-identity
   satellite repeats and multi-mapping intervals are excluded.
2. **Stage 2 (Multi-assembly opposing & shared-junction audit)**: Checks all
   independent datasets (deduplicated by normalized assembler method so multiple
   haplotypes from the same assembler are never double-counted) to (a) detect
   ``shared_junction = True`` biological translocations and (b) collect opposing
   assemblies where distinct contigs cover the left and right reference regions.
3. **Stage 3 (Bounded single-pass streaming raw-read junction assay)**: Extracts
   compact local flank windows around all proposed chimeric junctions and their
   opposing alternative contigs into ONE compact target FASTA, enforces a
   two-layer repeat/satellite circuit breaker (unique flanking shoulder k-mer
   complexity + alignment hit-saturation cap), and streams each read file in a
   **single sequential read pass** that simultaneously computes SHA-256 and feeds
   decompression (``pigz -dc`` / ``gzip -dc`` / raw) into ``minimap2`` before
   emitting a deterministic, hash-bound certificate validated by ``q0_breakpoints.review()``.
"""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join

try:
    from runtime_verification import FAST_STAT_MIN_BYTES, strict_verify
except ModuleNotFoundError:
    from ..runtime_verification import FAST_STAT_MIN_BYTES, strict_verify

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from typing import Mapping, Sequence
import zlib

from .common import canonical_json, read_tsv, sha256_bytes, sha256_file
from .q0_backbone_prepare import (
    FOREIGN_BLOCK_MIN_BP,
    FOREIGN_ID_DROP_MAX,
    MERGE_DIST,
    _trusted_hit,
    covered_bp,
    merge_collinear_blocks,
    secondary_refs,
)
from .q0_breakpoints import (
    INTERNAL_COLLAPSE_KIND,
    INTRA_REARRANGEMENT_KIND,
    MAX_BRACKET_BP,
    MAX_INTERNAL_COLLAPSE_BRACKET_BP,
    MIN_INTRA_WITNESS_SEPARATION_BP,
    MIN_READ_EVIDENCE_ARM_BP,
    READ_EVIDENCE_ADMISSION,
    READ_FIRST_ADMISSION,
    SCHEMA,
    ULTRA_WIDE_BRACKET_BP,
    ULTRA_WIDE_MIN_ALT_EACH,
    ULTRA_WIDE_MIN_CONTROLS_EACH,
    ULTRA_WIDE_MIN_CONTROLS_TOTAL,
    WIDE_TRANSLOCATION_KIND,
    arms,
    is_junction_admitted,
    review,
)
from .q0_sources import Q0EvidenceError
from .source_store import open_sources


# ---------------------------------------------------------------------------
# Configuration & data structures
# ---------------------------------------------------------------------------

INTERNAL_JUMP_MAX_Q_GAP_BP = MAX_INTERNAL_COLLAPSE_BRACKET_BP
INTERNAL_JUMP_MIN_REF_GAP_BP = 1_000_000
INTERNAL_JUMP_MIN_BLOCK_BP = FOREIGN_BLOCK_MIN_BP
INTERNAL_JUMP_MIN_OPPOSING_REF_FRAC = 0.50
INTERNAL_JUMP_MIN_OPPOSING_REF_BP = 1_000_000


@dataclass(frozen=True)
class ChimeraConfig:
    """Thresholds for Stage 1 discovery and Stage 2 opposing/shared audit."""

    min_arm_bp: int = 1_000_000
    min_subblock_bp: int = FOREIGN_BLOCK_MIN_BP
    max_bracket_bp: int = MAX_BRACKET_BP
    max_identity_drop: float = FOREIGN_ID_DROP_MAX
    min_exclusive_fraction: float = 0.50
    min_intra_ref_jump_bp: int = 500_000
    min_intra_arm_bp: int | None = None
    internal_jump_max_q_gap_bp: int = INTERNAL_JUMP_MAX_Q_GAP_BP
    internal_jump_min_ref_gap_bp: int = INTERNAL_JUMP_MIN_REF_GAP_BP
    internal_jump_min_block_bp: int = INTERNAL_JUMP_MIN_BLOCK_BP
    internal_jump_min_opposing_ref_frac: float = INTERNAL_JUMP_MIN_OPPOSING_REF_FRAC
    internal_jump_min_opposing_ref_bp: int = INTERNAL_JUMP_MIN_OPPOSING_REF_BP
    witness_ref_tol_bp: int = 250_000
    min_witness_arm_bp: int = 50_000
    shared_ref_tol_bp: int = 500_000
    shared_q_gap_max_bp: int = 250_000
    min_shared_arm_bp: int = 100_000
    min_same_contig_witness_sep_bp: int = 500_000


@dataclass(frozen=True)
class AssayConfig:
    """Thresholds for Stage 3 bounded local raw-read junction assay & repeat circuit breaker."""

    flank_bp: int = 35_000
    min_anchor_bp: int = 1_000
    min_span_anchor_bp: int = 500
    hifi_min_span_anchor_bp: int = 2_000
    hifi_long_read_min_bp: int = 10_000
    control_offset_bp: int = 15_000
    min_alt_advantage_bp: int = 500
    hifi_min_identity: float = 0.95
    hifi_min_span_identity: float = 0.985
    ont_min_identity: float = 0.80
    ont_min_span_identity: float = 0.80
    max_clip_fraction: float = 0.15
    max_span_clip_fraction: float = 0.25
    hifi_max_span_clip_fraction: float = 0.05
    edge_slack_bp: int = 500
    breakpoint_clip_tol_bp: int = 1_000
    min_controls_powered: int = 5
    # High-copy repeat / satellite circuit breaker parameters
    shoulder_bp: int = 10_000
    complexity_k: int = 11
    min_shoulder_complexity: float = 0.35
    min_shoulder_valid_fraction: float = 0.50
    max_cross_shoulder_overlap: float = 0.50
    outward_control_max_dist_bp: int = 250_000
    outward_control_step_bp: int = 25_000
    outward_control_window_bp: int = 50_000
    outward_control_min_complexity: float = 0.50
    max_candidate_hits: int = 25_000
    max_control_depth: int = 500
    ont_fallback_min_read_len: int = 15_000
    ont_direct_min_bracket_bp: int = 30_000
    stream_chunk_bytes: int = 16 << 20
    stream_queue_chunks: int = 4
    wide_bracket_max_flank_bp: int = 100_000
    wide_bracket_flank_margin_bp: int = 25_000
    ont_edge_slack_bp: int = 2_000


@dataclass(frozen=True)
class PafHit:
    qs: int
    qe: int
    strand: str
    target: str
    rs: int
    re: int
    mq: int
    is_window: bool
    nm: int
    al: int
    has_cigar: bool
    cigar: str | None = None

    @property
    def identity(self) -> float:
        return (self.nm / self.al) if self.al > 0 else 1.0


@dataclass(frozen=True)
class CollinearBlock:
    target: str
    strand: str
    q_start: int
    q_end: int
    r_start: int
    r_end: int
    q_cov: int
    r_cov: int
    ref_at_q_start: int
    ref_at_q_end: int
    q_ivs: tuple[tuple[int, int], ...]
    r_ivs: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class CandidateJunction:
    dataset: str
    contig: str
    contig_length: int
    left_target: str
    left_strand: str
    left_edge: int
    left_ref_edge: int
    left_arm_bp: int
    right_target: str
    right_strand: str
    right_edge: int
    right_ref_edge: int
    right_arm_bp: int
    primary_identity: float
    kind: str = "translocation"

    @property
    def bracket(self) -> tuple[int, int]:
        return (min(self.left_edge, self.right_edge), max(self.left_edge, self.right_edge))

    @property
    def bracket_bp(self) -> int:
        a, b = self.bracket
        return b - a

    @property
    def is_intra_chromosomal(self) -> bool:
        return self.left_target == self.right_target

    @property
    def is_internal_collapse(self) -> bool:
        return self.kind == INTERNAL_COLLAPSE_KIND

    @property
    def is_intra_rearrangement(self) -> bool:
        return self.kind == INTRA_REARRANGEMENT_KIND

    @property
    def is_wide_translocation(self) -> bool:
        return self.kind == WIDE_TRANSLOCATION_KIND

    @property
    def is_wide_intra(self) -> bool:
        return self.is_internal_collapse or self.is_intra_rearrangement

    @property
    def is_wide_bracket(self) -> bool:
        return self.is_wide_intra or self.is_wide_translocation

    @property
    def ref_jump_bp(self) -> int | None:
        return abs(self.right_ref_edge - self.left_ref_edge) if self.is_intra_chromosomal else None

    @property
    def skipped_ref_interval(self) -> tuple[int, int] | None:
        if not self.is_wide_intra:
            return None
        lo, hi = sorted((self.left_ref_edge, self.right_ref_edge))
        return (lo, hi) if hi > lo else None


@dataclass(frozen=True)
class SkippedCandidate:
    dataset: str
    contig: str
    left_target: str
    left_strand: str
    left_edge: int
    left_arm_bp: int
    right_target: str
    right_strand: str
    right_edge: int
    right_arm_bp: int
    bracket_bp: int
    reason: str


@dataclass(frozen=True)
class OpposingWitness:
    dataset: str
    method: str
    left_contig: str
    right_contig: str
    left_q_pos: int
    right_q_pos: int
    left_contig_len: int
    right_contig_len: int
    left_span_margin_bp: int
    right_span_margin_bp: int
    left_dist_bp: int
    right_dist_bp: int
    left_arm_bp: int
    right_arm_bp: int
    collinear_separation_bp: int | None = None
    skipped_ref_cov_bp: int | None = None


@dataclass(frozen=True)
class OpposingAssessment:
    candidate: CandidateJunction
    candidate_method: str
    shared_junction: bool
    shared_datasets: tuple[str, ...]
    opposing_witnesses: tuple[OpposingWitness, ...]

    @property
    def distinct_opposing_methods(self) -> tuple[str, ...]:
        return tuple(sorted({w.method for w in self.opposing_witnesses}))

    @property
    def has_opposing_consensus(self) -> bool:
        return (not self.shared_junction) and len(self.distinct_opposing_methods) >= 2


@dataclass(frozen=True)
class AssayMetrics:
    libraries: tuple[str, ...]
    evidence_sha256: str
    powered: bool
    credible_spans: int
    left_controls: int
    right_controls: int
    left_alternative: int
    right_alternative: int
    alt_left_source: tuple[str, str, int] | None = None
    alt_right_source: tuple[str, str, int] | None = None
    repeat_breaker_reason: str | None = None
    left_shoulder_complexity: float | None = None
    right_shoulder_complexity: float | None = None
    cross_shoulder_overlap: float | None = None
    total_candidate_hits: int = 0
    outward_control_rescued: bool = False

    diagnostics: dict | None = None

    def to_certificate_dict(self) -> dict[str, object]:
        return {
            "libraries": list(self.libraries),
            "evidence_sha256": self.evidence_sha256,
            "powered": bool(self.powered),
            "credible_spans": int(self.credible_spans),
            "left_controls": int(self.left_controls),
            "right_controls": int(self.right_controls),
            "left_alternative": int(self.left_alternative),
            "right_alternative": int(self.right_alternative),
        }


@dataclass(frozen=True)
class TargetSpec:
    candidate_index: int
    junc_id: str
    junc_len: int
    local_a: int
    local_b: int
    alt_left_id: str | None
    alt_left_len: int
    local_alt_left: int
    alt_left_source: tuple[str, str, int] | None
    alt_right_id: str | None
    alt_right_len: int
    local_alt_right: int
    alt_right_source: tuple[str, str, int] | None
    left_shoulder_complexity: float = 1.0
    right_shoulder_complexity: float = 1.0
    cross_shoulder_overlap: float = 0.0
    pre_breaker_reason: str | None = None
    ctrl_left_id: str | None = None
    ctrl_left_len: int = 0
    local_ctrl_left: int = 0
    ctrl_right_id: str | None = None
    ctrl_right_len: int = 0
    local_ctrl_right: int = 0
    outward_control_rescued: bool = False
    source_start: int = 0
    outward_left: int | None = None
    outward_right: int | None = None


@dataclass(frozen=True)
class ReadAlignment:
    read_id: str
    qlen: int
    qs: int
    qe: int
    strand: str
    target_id: str
    tlen: int
    ts: int
    te: int
    nm: int
    al: int
    mq: int
    library_idx: int = 0

    @property
    def identity(self) -> float:
        return (self.nm / self.al) if self.al > 0 else 0.0


# ---------------------------------------------------------------------------
# Workspace HiFi discovery & minimap2 resolution
# ---------------------------------------------------------------------------


def discover_hifi_reads(
    server_dir: Path,
    explicit_hifi: Sequence[Path] = (),
) -> list[Path]:
    """Return HiFi read files from ``explicit_hifi`` or ``.runtime/refinement/config.json``.

    Strict policy: HiFi ONLY — never reads ``groups["ont"]``.
    """
    if explicit_hifi:
        return [Path(p).resolve() for p in explicit_hifi]
    config_path = Path(server_dir).resolve() / ".runtime" / "refinement" / "config.json"
    if not config_path.is_file():
        return []
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Q0EvidenceError(f"invalid refinement config {config_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise Q0EvidenceError(f"invalid refinement config object: {config_path}")
    groups = payload.get("groups")
    if not isinstance(groups, dict):
        return []
    raw_hifi = groups.get("hifi")
    if not isinstance(raw_hifi, list):
        return []
    resolved: list[Path] = []
    root = Path(server_dir).resolve()
    for item in raw_hifi:
        if not isinstance(item, str) or not item.strip():
            continue
        p = Path(item)
        resolved.append(p.resolve() if p.is_absolute() else (root / p).resolve())
    return resolved


def discover_ont_reads(
    server_dir: Path,
    explicit_ont: Sequence[Path] = (),
) -> list[Path]:
    """Return ONT read files from ``explicit_ont`` or ``.runtime/refinement/config.json``.

    Used exclusively as a targeted fallback for wide-bracket (``> 10 kb``) intra-chromosomal
    misjoin candidates that cannot be spanned by shorter HiFi reads.
    """
    if explicit_ont:
        return [Path(p).resolve() for p in explicit_ont]
    config_path = Path(server_dir).resolve() / ".runtime" / "refinement" / "config.json"
    if not config_path.is_file():
        return []
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    groups = payload.get("groups")
    if not isinstance(groups, dict):
        return []
    raw_ont = groups.get("ont")
    if not isinstance(raw_ont, list):
        return []
    resolved: list[Path] = []
    root = Path(server_dir).resolve()
    for item in raw_ont:
        if not isinstance(item, str) or not item.strip():
            continue
        p = Path(item)
        resolved_p = p.resolve() if p.is_absolute() else (root / p).resolve()
        if resolved_p.is_file():
            resolved.append(resolved_p)
    return resolved


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def resolve_minimap2(
    server_dir: Path,
    explicit: str | None = None,
    paf_paths: Mapping[str, Path] | None = None,
) -> str | None:
    """Resolve ``minimap2`` via explicit flag -> ``PATH`` -> ``runs/*_vs_ref/command.sh``."""
    if explicit:
        if "/" in explicit:
            candidate = Path(explicit).resolve()
            return str(candidate) if _is_executable_file(candidate) else None
        return shutil.which(explicit)

    on_path = shutil.which("minimap2")
    if on_path:
        return str(Path(on_path).resolve())

    command_scripts: list[Path] = []
    if paf_paths:
        for paf in paf_paths.values():
            script = Path(paf).parent / "command.sh"
            if script.is_file():
                command_scripts.append(script)
    else:
        runs_dir = workspace_join(Path(server_dir).resolve(), "runs")
        if runs_dir.is_dir():
            command_scripts.extend(sorted(runs_dir.glob("*_vs_ref/command.sh")))

    for script in command_scripts:
        try:
            text = script.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                tokens = shlex.split(line)
            except ValueError:
                tokens = line.split()
            for idx, tok in enumerate(tokens):
                # Direct executable path ending in /minimap2
                if tok.endswith("/minimap2"):
                    cand = Path(tok)
                    if _is_executable_file(cand):
                        return str(cand.resolve())
                # Option pair --minimap2 <path>
                if tok == "--minimap2" and idx + 1 < len(tokens):
                    nxt = tokens[idx + 1]
                    if "/" in nxt:
                        cand = Path(nxt)
                        if _is_executable_file(cand):
                            return str(cand.resolve())
                if tok.startswith("--minimap2="):
                    val = tok.split("=", 1)[1]
                    if "/" in val:
                        cand = Path(val)
                        if _is_executable_file(cand):
                            return str(cand.resolve())
                # Environment variable MINIMAP2=... or PATH=...
                if tok.startswith("MINIMAP2="):
                    val = tok.split("=", 1)[1]
                    cand = Path(val)
                    if _is_executable_file(cand):
                        return str(cand.resolve())
                if tok.startswith("PATH="):
                    for entry in tok.split("=", 1)[1].split(":"):
                        if not entry or entry.startswith("$"):
                            continue
                        cand = Path(entry) / "minimap2"
                        if _is_executable_file(cand):
                            return str(cand.resolve())
    return None


# ---------------------------------------------------------------------------
# FAI & FASTA helpers (bounded random access; never stages whole genomes)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FaiEntry:
    name: str
    length: int
    offset: int
    linebases: int
    linewidth: int


def read_fai(path: Path) -> dict[str, _FaiEntry]:
    entries: dict[str, _FaiEntry] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            fields = text.split("\t")
            if len(fields) < 5:
                continue
            name = fields[0]
            entries[name] = _FaiEntry(
                name=name,
                length=int(fields[1]),
                offset=int(fields[2]),
                linebases=int(fields[3]),
                linewidth=int(fields[4]),
            )
    return entries


def read_fasta_lengths(fasta_path: Path, fai_path: Path | None = None) -> dict[str, int]:
    candidate_fai = fai_path if fai_path and fai_path.is_file() else Path(f"{fasta_path}.fai")
    if candidate_fai.is_file():
        return {name: entry.length for name, entry in read_fai(candidate_fai).items()}
    lengths: dict[str, int] = {}
    name: str | None = None
    total = 0
    with fasta_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            s = line.strip()
            if not s:
                continue
            if s.startswith(">"):
                if name is not None:
                    lengths[name] = total
                name = s[1:].split()[0]
                total = 0
            else:
                total += len(s)
    if name is not None:
        lengths[name] = total
    return lengths


def extract_fasta_slice(
    fasta_path: Path,
    contig: str,
    start: int,
    end: int,
    *,
    fai_path: Path | None = None,
    fai_cache: dict[Path, dict[str, _FaiEntry]] | None = None,
) -> str:
    """Read [start, end) from a single FASTA record using O(end-start) pread."""
    if start >= end:
        return ""
    candidate_fai = fai_path if fai_path and fai_path.is_file() else Path(f"{fasta_path}.fai")
    if candidate_fai.is_file():
        entries = fai_cache.get(candidate_fai) if fai_cache is not None else None
        if entries is None:
            entries = read_fai(candidate_fai)
            if fai_cache is not None:
                fai_cache[candidate_fai] = entries
        entry = entries.get(contig)
        if entry is not None and 0 <= start < end <= entry.length and entry.linebases > 0:
            a = entry.offset + (start // entry.linebases) * entry.linewidth + (start % entry.linebases)
            last = end - 1
            z = entry.offset + (last // entry.linebases) * entry.linewidth + (last % entry.linebases) + 1
            fd = os.open(fasta_path, os.O_RDONLY)
            try:
                raw = os.pread(fd, z - a, a)
            finally:
                os.close(fd)
            seq = raw.replace(b"\n", b"").replace(b"\r", b"").decode("ascii").upper()
            if len(seq) == end - start:
                return seq
    with open_sources([("src", fasta_path, fai_path)]) as catalog:
        return str(catalog["src", contig][start:end]).upper()


def _slice_sequence(
    ds: str,
    contig: str,
    start: int,
    end: int,
    *,
    sequences: Mapping[tuple[str, str], object] | None,
    fasta_paths: Mapping[str, Path],
    fai_paths: Mapping[str, Path | None] | None = None,
    fai_cache: dict[Path, dict[str, _FaiEntry]] | None = None,
) -> str:
    if sequences is not None and (ds, contig) in sequences:
        return str(sequences[ds, contig][start:end]).upper()
    fai = fai_paths.get(ds) if fai_paths else None
    return extract_fasta_slice(fasta_paths[ds], contig, start, end, fai_path=fai, fai_cache=fai_cache)


# ---------------------------------------------------------------------------
# High-copy repeat / satellite shoulder complexity check
# ---------------------------------------------------------------------------


def _shoulder_kmer_profile(sequence: str, k: int = 11) -> tuple[float, float, set[str]]:
    """Return ``(distinct_ratio, valid_fraction, distinct_kmers)`` for a flanking shoulder."""
    n = len(sequence)
    if n < k:
        return 0.0, 0.0, set()
    total_windows = n - k + 1
    valid = 0
    kmers: set[str] = set()
    seq = sequence.upper()
    for i in range(total_windows):
        sub = seq[i : i + k]
        if "N" in sub:
            continue
        valid += 1
        kmers.add(sub)
    valid_fraction = valid / total_windows if total_windows > 0 else 0.0
    distinct_ratio = (len(kmers) / valid) if valid > 0 else 0.0
    return distinct_ratio, valid_fraction, kmers


def assess_flank_uniqueness(
    junc_seq: str,
    local_a: int,
    local_b: int,
    cfg: AssayConfig,
) -> tuple[float, float, float, str | None]:
    """Check whether both flanking shoulders outside ``[local_a, local_b]`` are unique DNA.

    Returns ``(left_complexity, right_complexity, cross_overlap, breaker_reason)``.
    Trips if either shoulder is too short, N-dominated, low-complexity tandem/satellite
    sequence, or shares excessive k-mer overlap with the opposite shoulder.
    """
    k = cfg.complexity_k
    left_len = min(cfg.shoulder_bp, local_a)
    right_len = min(cfg.shoulder_bp, len(junc_seq) - local_b)
    if left_len < max(k, cfg.min_anchor_bp) or right_len < max(k, cfg.min_anchor_bp):
        return 0.0, 0.0, 0.0, "insufficient_flanking_shoulder"

    left_seq = junc_seq[local_a - left_len : local_a]
    right_seq = junc_seq[local_b : local_b + right_len]

    l_comp, l_valid, l_kmers = _shoulder_kmer_profile(left_seq, k)
    r_comp, r_valid, r_kmers = _shoulder_kmer_profile(right_seq, k)

    if l_valid < cfg.min_shoulder_valid_fraction or r_valid < cfg.min_shoulder_valid_fraction:
        return l_comp, r_comp, 0.0, "ambiguous_n_flanking_shoulder"

    denom = min(len(l_kmers), len(r_kmers))
    cross_overlap = (len(l_kmers & r_kmers) / denom) if denom > 0 else 1.0

    if l_comp < cfg.min_shoulder_complexity or r_comp < cfg.min_shoulder_complexity:
        return l_comp, r_comp, cross_overlap, "low_complexity_repeat_flank"

    if cross_overlap >= cfg.max_cross_shoulder_overlap:
        return l_comp, r_comp, cross_overlap, "homologous_repeat_shoulders"

    return l_comp, r_comp, cross_overlap, None


# ---------------------------------------------------------------------------
# Assembler method inference (prevents haplotype double-counting)
# ---------------------------------------------------------------------------

_KNOWN_ASSEMBLERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hifiasm", re.compile(r"(?:hifiasm|(?:^|[._-])bp[._-](?:p|a|hap[12])[._-]ctg|(?:^|[._-])[pa][._-]ctg(?=$|[._-]))")),
    ("verkko", re.compile(r"verkko")),
    ("flye", re.compile(r"flye")),
    ("nextdenovo", re.compile(r"nextdenovo")),
    ("shasta", re.compile(r"shasta")),
    ("canu", re.compile(r"(?:hi)?canu")),
    ("lja", re.compile(r"(?:^|[._-])lja(?=$|[._-])")),
    ("pecat", re.compile(r"pecat")),
    ("wtdbg2", re.compile(r"(?:wtdbg2?|redbean)")),
    ("necat", re.compile(r"necat")),
    ("peregrine", re.compile(r"peregrine")),
    ("raven", re.compile(r"(?:^|[._-])raven(?=$|[._-])")),
    ("spades", re.compile(r"spades")),
    ("masurca", re.compile(r"masurca")),
    ("smartdenovo", re.compile(r"smartdenovo")),
    ("mecat", re.compile(r"mecat")),
    ("miniasm", re.compile(r"miniasm")),
    ("falcon", re.compile(r"falcon")),
    ("abyss", re.compile(r"abyss")),
    ("soapdenovo", re.compile(r"soapdenovo")),
)

_HIFIASM_CONTIG_RE = re.compile(r"^(?:ptg|h[12]tg|utg)\d+[lc]$")
_GENERIC_HAP_TOKENS = frozenset(
    {
        "hap",
        "hap1",
        "hap2",
        "hap12",
        "hap21",
        "h1",
        "h2",
        "h12",
        "mat",
        "pat",
        "maternal",
        "paternal",
        "pri",
        "alt",
        "primary",
        "alternate",
        "ctg",
        "ctgs",
        "contig",
        "contigs",
        "all",
        "asm",
        "assembly",
        "hifi",
        "ont",
        "ul",
        "clr",
        "hybrid",
        "output",
        "prefix",
    }
)


def infer_assembler_method(
    dataset_name: str,
    assembler: str = "",
    contig_names: Sequence[str] = (),
) -> str:
    """Normalize an assembly dataset's method so same-assembler haplotypes collapse."""
    raw_asm = (assembler or "").strip()
    raw_ds = (dataset_name or "").strip()
    candidates = []
    if raw_asm and raw_asm.lower() not in {"unknown", "na", "none", "null", "-"}:
        candidates.append(raw_asm.lower())
    if raw_ds and raw_ds.lower() not in candidates:
        candidates.append(raw_ds.lower())

    for text in candidates:
        for method, pattern in _KNOWN_ASSEMBLERS:
            if pattern.search(text):
                return method

    if contig_names:
        sample = list(contig_names[:200])
        hifiasm_hits = sum(1 for name in sample if _HIFIASM_CONTIG_RE.match(name))
        if sample and hifiasm_hits * 2 >= len(sample):
            return "hifiasm"

    base = candidates[0] if candidates else "unknown"
    stripped = re.sub(r"^ds\d+[._-]+", "", base)
    tokens = [tok for tok in re.split(r"[._\-\s/]+", stripped) if tok]
    core = [tok for tok in tokens if tok not in _GENERIC_HAP_TOKENS]
    if core:
        return "_".join(core)
    if tokens and all(tok in _GENERIC_HAP_TOKENS for tok in tokens):
        return "haplotype_assembly"
    return base or "unknown"


# ---------------------------------------------------------------------------
# PAF parsing, CIGAR projection, and Stage 1 candidate discovery
# ---------------------------------------------------------------------------


def _flip_strand(strand: str) -> str:
    return "-" if strand == "+" else "+"


def _project_ref_to_query(hit: PafHit, ref_pos: int) -> int:
    """Project a reference coordinate onto query coordinates of a PAF hit."""
    if ref_pos <= hit.rs:
        return hit.qs if hit.strand == "+" else hit.qe
    if ref_pos >= hit.re:
        return hit.qe if hit.strand == "+" else hit.qs
    if hit.cigar:
        q_off = 0
        r_cur = hit.rs
        q_at: int | None = None
        consumed = 0
        for m in re.finditer(r"(\d+)([MIDN=X])", hit.cigar):
            if m.start() != consumed:
                q_at = None
                break
            consumed = m.end()
            n = int(m.group(1))
            op = m.group(2)
            if op in ("M", "=", "X"):
                if r_cur <= ref_pos <= r_cur + n:
                    q_at = q_off + (ref_pos - r_cur)
                    break
                r_cur += n
                q_off += n
            elif op in ("D", "N"):
                if r_cur <= ref_pos <= r_cur + n:
                    q_at = q_off
                    break
                r_cur += n
            elif op == "I":
                q_off += n
        if q_at is not None:
            q_at = max(0, min(hit.qe - hit.qs, q_at))
            return (hit.qs + q_at) if hit.strand == "+" else (hit.qe - q_at)
    frac = (ref_pos - hit.rs) / max(1, hit.re - hit.rs)
    q_at = int(round(frac * (hit.qe - hit.qs)))
    q_at = max(0, min(hit.qe - hit.qs, q_at))
    return (hit.qs + q_at) if hit.strand == "+" else (hit.qe - q_at)


def parse_dataset_paf(
    ds: str,
    paf_path: Path,
    primary_refs: Mapping[str, int],
    contig_lengths: Mapping[str, int],
    *,
    keep_cigar: bool = False,
) -> tuple[
    dict[str, list[PafHit]],
    dict[str, list[tuple[int, int, bool]]],
]:
    """Parse one dataset-vs-ref PAF into trusted hits and all primary-ref clip rows."""
    trusted_by_contig: dict[str, list[PafHit]] = defaultdict(list)
    all_primary_spans: dict[str, list[tuple[int, int, bool]]] = defaultdict(list)
    with paf_path.open("rb") as stream:
        for raw_line in stream:
            if not raw_line.strip():
                continue
            parts = raw_line.split(None, 12)
            if len(parts) < 12:
                continue
            q = parts[0].decode()
            t = parts[5].decode()
            if t not in primary_refs or q not in contig_lengths:
                continue
            ql = int(parts[1])
            tl = int(parts[6])
            if ql != contig_lengths[q] or tl != primary_refs[t]:
                raise Q0EvidenceError(f"PAF length differs from FASTA: {ds}:{q} vs {t}")
            qs = int(parts[2])
            qe = int(parts[3])
            strand = parts[4].decode()
            rs = int(parts[7])
            re_ = int(parts[8])
            nm = int(parts[9])
            al = int(parts[10])
            mq = int(parts[11])
            tags = parts[12] if len(parts) > 12 else b""
            tag_tokens = tags.split() if tags else ()
            is_window = any(tok.startswith(b"zw:Z:gpm_window_") for tok in tag_tokens)
            cigar_token = next((tok for tok in tag_tokens if tok.startswith(b"cg:Z:")), None)
            has_cigar = cigar_token is not None
            all_primary_spans[q].append((qs, qe, has_cigar))
            if not _trusted_hit(mq, is_window):
                continue
            cigar_str = (
                cigar_token[5:].decode("ascii", errors="replace")
                if (keep_cigar and cigar_token is not None)
                else None
            )
            trusted_by_contig[q].append(
                PafHit(
                    qs=qs,
                    qe=qe,
                    strand=strand,
                    target=t,
                    rs=rs,
                    re=re_,
                    mq=mq,
                    is_window=is_window,
                    nm=nm,
                    al=al,
                    has_cigar=has_cigar,
                    cigar=cigar_str,
                )
            )
    return trusted_by_contig, all_primary_spans


def _can_merge_blocks_no_large_skip(left, right, strand: str, min_ref_gap_bp: int) -> bool:
    r_gap = right[2] - left[3]
    q_gap = (right[0] - left[1]) if strand == "+" else (left[0] - right[1])
    if r_gap >= min_ref_gap_bp and r_gap - max(0, q_gap) >= min_ref_gap_bp:
        return False
    limit = max(MERGE_DIST, min(left[6], right[6]))
    return r_gap >= -limit and q_gap >= -limit and abs(r_gap - q_gap) <= limit


def _merge_collinear_blocks_no_large_skip(spans, strand: str, min_ref_gap_bp: int):
    """Merge collinear hits without bridging across >= min_ref_gap_bp reference collapses."""
    ordered = sorted(spans, key=lambda row: (row[2], row[3], row[0], row[1]))
    blocks = []  # [qs, qe, rs, re, q_ivs, r_ivs, q_cov]
    for qs, qe, rs, re in ordered:
        cand = [qs, qe, rs, re, [(qs, qe)], [(rs, re)], qe - qs]
        best_idx = None
        best_key = None
        for idx in range(len(blocks) - 1, -1, -1):
            block = blocks[idx]
            if _can_merge_blocks_no_large_skip(block, cand, strand, min_ref_gap_bp):
                r_gap = rs - block[3]
                q_gap = (qs - block[1]) if strand == "+" else (block[0] - qe)
                key = (-block[6], abs(r_gap - q_gap), abs(r_gap))
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx
        if best_idx is not None:
            block = blocks[best_idx]
            block[0] = min(block[0], qs)
            block[1] = max(block[1], qe)
            block[2] = min(block[2], rs)
            block[3] = max(block[3], re)
            block[4].append((qs, qe))
            block[5].append((rs, re))
            block[6] = covered_bp(block[4])
        else:
            blocks.append(cand)
    changed = True
    while changed and len(blocks) > 1:
        changed = False
        blocks.sort(key=lambda block: (block[2], -block[3]))
        merged = []
        for block in blocks:
            best_idx = None
            best_key = None
            for idx in range(len(merged) - 1, -1, -1):
                left = merged[idx]
                if _can_merge_blocks_no_large_skip(left, block, strand, min_ref_gap_bp):
                    r_gap = block[2] - left[3]
                    q_gap = (block[0] - left[1]) if strand == "+" else (left[0] - block[1])
                    key = (-left[6], abs(r_gap - q_gap), abs(r_gap))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_idx = idx
            if best_idx is not None:
                left = merged[best_idx]
                left[0] = min(left[0], block[0])
                left[1] = max(left[1], block[1])
                left[2] = min(left[2], block[2])
                left[3] = max(left[3], block[3])
                left[4].extend(block[4])
                left[5].extend(block[5])
                left[6] = covered_bp(left[4])
                changed = True
            else:
                merged.append(block)
        blocks = merged
    return blocks


def _build_collinear_blocks(
    hits: Sequence[PafHit],
    *,
    min_identity: float,
    min_block_bp: int,
    max_ref_skip_bp: int | None = None,
) -> list[CollinearBlock]:
    by_axis: dict[tuple[str, str], list[PafHit]] = defaultdict(list)
    for h in hits:
        if h.al > 0 and h.identity < min_identity:
            continue
        by_axis[(h.target, h.strand)].append(h)

    result: list[CollinearBlock] = []
    for (target, strand), group in sorted(by_axis.items()):
        spans = [(h.qs, h.qe, h.rs, h.re) for h in group]
        ref_for_qs: dict[int, list[int]] = defaultdict(list)
        ref_for_qe: dict[int, list[int]] = defaultdict(list)
        for h in group:
            ref_for_qs[h.qs].append(h.rs if strand == "+" else h.re)
            ref_for_qe[h.qe].append(h.re if strand == "+" else h.rs)

        raw_blocks = (
            _merge_collinear_blocks_no_large_skip(spans, strand, max_ref_skip_bp)
            if max_ref_skip_bp is not None
            else merge_collinear_blocks(spans, strand)
        )
        for raw in raw_blocks:
            q_start, q_end, r_start, r_end, q_ivs, r_ivs, q_cov = raw
            if q_cov < min_block_bp:
                continue
            r_cov = covered_bp(r_ivs)
            qs_refs = [r for r in ref_for_qs.get(q_start, ()) if r_start <= r <= r_end]
            qe_refs = [r for r in ref_for_qe.get(q_end, ()) if r_start <= r <= r_end]
            ref_at_qs = (min(qs_refs) if strand == "+" else max(qs_refs)) if qs_refs else (r_start if strand == "+" else r_end)
            ref_at_qe = (max(qe_refs) if strand == "+" else min(qe_refs)) if qe_refs else (r_end if strand == "+" else r_start)
            result.append(
                CollinearBlock(
                    target=target,
                    strand=strand,
                    q_start=q_start,
                    q_end=q_end,
                    r_start=r_start,
                    r_end=r_end,
                    q_cov=q_cov,
                    r_cov=r_cov,
                    ref_at_q_start=ref_at_qs,
                    ref_at_q_end=ref_at_qe,
                    q_ivs=tuple(q_ivs),
                    r_ivs=tuple(r_ivs),
                )
            )
    return result


def _primary_identity_for_contig(hits: Sequence[PafHit]) -> tuple[str | None, float]:
    by_target: dict[str, list[PafHit]] = defaultdict(list)
    for h in hits:
        by_target[h.target].append(h)
    if not by_target:
        return None, 1.0
    primary_target = max(
        sorted(by_target),
        key=lambda t: (covered_bp((h.qs, h.qe) for h in by_target[t]), t),
    )
    on_hits = by_target[primary_target]
    on_al = sum(h.al for h in on_hits if h.al > 0)
    on_id = (sum(h.nm for h in on_hits if h.al > 0) / on_al) if on_al > 0 else 1.0
    return primary_target, on_id


def _filter_nonredundant_blocks(
    blocks: Sequence[CollinearBlock],
    *,
    min_exclusive_fraction: float,
) -> list[CollinearBlock]:
    """Drop multi-mapping or embedded blocks that lack unique query bases vs other chromosomes.

    Evaluates exclusivity symmetrically against ALL blocks on other chromosomes so
    identical multi-mappers across N chromosomes are ALL dropped rather than letting
    one arbitrary tie-winner survive.
    """
    unique_blocks: list[CollinearBlock] = []
    for cand in blocks:
        other_chr_ivs = [
            iv
            for other in blocks
            if other.target != cand.target
            for iv in other.q_ivs
        ]
        if other_chr_ivs:
            base = covered_bp(other_chr_ivs)
            union = covered_bp(other_chr_ivs + list(cand.q_ivs))
            exclusive = union - base
            if exclusive < cand.q_cov * min_exclusive_fraction:
                continue
        unique_blocks.append(cand)

    ranked = sorted(unique_blocks, key=lambda b: (-b.q_cov, -b.r_cov, b.q_start, b.target, b.strand))
    kept: list[CollinearBlock] = []
    for cand in ranked:
        # Containment is only redundancy on the same reference chromosome. A block on a
        # different chromosome that a merged host block happens to span is the
        # cross-chromosome junction itself; dropping it would hide the translocation from
        # Stage 1. Same-chromosome opposite-strand inversions remain contained so a
        # continuous host carrier is not split into bogus intra-chromosomal pairs.
        if any(
            other.target == cand.target
            and other.q_start <= cand.q_start
            and cand.q_end <= other.q_end
            for other in kept
        ):
            continue
        same_chr_ivs = [iv for other in kept if other.target == cand.target for iv in other.q_ivs]
        if same_chr_ivs:
            base = covered_bp(same_chr_ivs)
            union = covered_bp(same_chr_ivs + list(cand.q_ivs))
            if (union - base) < cand.q_cov * min_exclusive_fraction:
                continue
        kept.append(cand)
    kept.sort(key=lambda b: (b.q_start, b.q_end, b.target, b.strand))
    return kept


def _collinear_block_from_pairs(
    target: str,
    strand: str,
    ivs: Sequence[tuple[tuple[int, int], tuple[int, int]]],
) -> CollinearBlock | None:
    """Reconstruct a CollinearBlock from paired (q_iv, r_iv) hits respecting strand orientation."""
    if not ivs:
        return None
    q_ivs = tuple(q for q, _ in ivs)
    r_ivs = tuple(r for _, r in ivs)
    q_cov = covered_bp(q_ivs)
    if q_cov <= 0:
        return None
    q_start = min(q[0] for q in q_ivs)
    q_end = max(q[1] for q in q_ivs)
    r_start = min(r[0] for r in r_ivs)
    r_end = max(r[1] for r in r_ivs)
    if strand == "+":
        qs_refs = [r[0] for q, r in ivs if q[0] == q_start]
        qe_refs = [r[1] for q, r in ivs if q[1] == q_end]
        ref_at_q_start = min(qs_refs) if qs_refs else r_start
        ref_at_q_end = max(qe_refs) if qe_refs else r_end
    else:
        qs_refs = [r[1] for q, r in ivs if q[0] == q_start]
        qe_refs = [r[0] for q, r in ivs if q[1] == q_end]
        ref_at_q_start = max(qs_refs) if qs_refs else r_end
        ref_at_q_end = min(qe_refs) if qe_refs else r_start
    return CollinearBlock(
        target=target,
        strand=strand,
        q_start=q_start,
        q_end=q_end,
        r_start=r_start,
        r_end=r_end,
        q_cov=q_cov,
        r_cov=covered_bp(r_ivs),
        ref_at_q_start=ref_at_q_start,
        ref_at_q_end=ref_at_q_end,
        q_ivs=q_ivs,
        r_ivs=r_ivs,
    )


def _split_block_at_foreign_pocket(
    block: CollinearBlock,
    pocket_start: int,
    pocket_end: int,
    *,
    max_boundary_tol_bp: int = MAX_BRACKET_BP,
) -> list[CollinearBlock]:
    """Split one merged host block into the two flanks outside an embedded foreign pocket.

    Every constituent hit of ``block`` must sit cleanly on the left or right flank (allowing
    bounded micro-homology overlap or unaligned gap up to ``max_boundary_tol_bp`` at each
    pocket boundary). If any host hit bridges across or lies inside the pocket interior, or
    if either flank does not meet the pocket within ``max_boundary_tol_bp``, returns ``[]``
    so the caller keeps the original block rather than fabricating coordinates.
    """
    if (
        max_boundary_tol_bp < 0
        or not (block.q_start < pocket_start < pocket_end < block.q_end)
        or len(block.q_ivs) != len(block.r_ivs)
        or len(block.q_ivs) < 2
    ):
        return []

    left_ivs: list[tuple[tuple[int, int], tuple[int, int]]] = []
    right_ivs: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for q, r in zip(block.q_ivs, block.r_ivs):
        qs, qe = q
        is_left = (qe <= pocket_start) or (
            qs < pocket_start < qe <= pocket_start + max_boundary_tol_bp and qe < pocket_end
        )
        is_right = (qs >= pocket_end) or (
            pocket_end - max_boundary_tol_bp <= qs < pocket_end < qe and qs > pocket_start
        )
        if is_left and not is_right:
            left_ivs.append((q, r))
        elif is_right and not is_left:
            right_ivs.append((q, r))
        else:
            # Hit bridges across the pocket interior, lies inside the pocket, or protrudes
            # deeper than max_boundary_tol_bp: never drop host hits or fabricate a split.
            return []

    if not left_ivs or not right_ivs:
        return []

    left_q_end = max(q[1] for q, _ in left_ivs)
    right_q_start = min(q[0] for q, _ in right_ivs)
    if (
        abs(pocket_start - left_q_end) > max_boundary_tol_bp
        or abs(right_q_start - pocket_end) > max_boundary_tol_bp
    ):
        return []

    left_piece = _collinear_block_from_pairs(block.target, block.strand, left_ivs)
    right_piece = _collinear_block_from_pairs(block.target, block.strand, right_ivs)
    if left_piece is None or right_piece is None:
        return []
    return [left_piece, right_piece]


def _candidate_foreign_pockets(
    block: CollinearBlock,
    all_blocks: Sequence[CollinearBlock],
    max_boundary_tol_bp: int,
) -> list[tuple[int, int]]:
    """Return deterministic candidate foreign pocket spans strictly inside ``block``."""
    embedded = [
        other
        for other in all_blocks
        if other.target != block.target
        and block.q_start < other.q_start
        and other.q_end < block.q_end
    ]
    if not embedded:
        return []
    embedded.sort(key=lambda b: (-b.q_cov, b.q_start, b.q_end, b.target, b.strand))
    spans: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for other in embedded:
        span = (other.q_start, other.q_end)
        if span not in seen:
            seen.add(span)
            spans.append(span)
    # Also include merged contiguous runs of embedded foreign blocks (e.g. an inverted or
    # multi-block foreign insertion whose outer edges meet the host flanks).
    by_pos = sorted(embedded, key=lambda b: (b.q_start, b.q_end))
    run_start, run_end = by_pos[0].q_start, by_pos[0].q_end
    for other in by_pos[1:]:
        if other.q_start <= run_end + max_boundary_tol_bp:
            run_end = max(run_end, other.q_end)
        else:
            if (run_start, run_end) not in seen:
                seen.add((run_start, run_end))
                spans.append((run_start, run_end))
            run_start, run_end = other.q_start, other.q_end
    if (run_start, run_end) not in seen:
        seen.add((run_start, run_end))
        spans.append((run_start, run_end))
    return spans


def _expose_embedded_foreign_blocks(
    blocks: Sequence[CollinearBlock],
    *,
    max_boundary_tol_bp: int = MAX_BRACKET_BP,
) -> list[CollinearBlock]:
    """Iteratively split host mega-blocks around all qualifying embedded foreign pockets.

    ``merge_collinear_blocks`` joins same-axis rows that are collinear in reference order, so a
    query that inserts one or more foreign-chromosome arms between flanking arms of a host
    chromosome collapses the host into one mega-block. Each split strictly partitions the host
    block's constituent hits into smaller pieces, guaranteeing deterministic termination.
    """
    worklist: list[CollinearBlock] = list(blocks)
    result: list[CollinearBlock] = []
    while worklist:
        block = worklist.pop(0)
        pockets = _candidate_foreign_pockets(block, blocks, max_boundary_tol_bp)
        split_pieces: list[CollinearBlock] = []
        for pocket_start, pocket_end in pockets:
            split_pieces = _split_block_at_foreign_pocket(
                block,
                pocket_start,
                pocket_end,
                max_boundary_tol_bp=max_boundary_tol_bp,
            )
            if split_pieces:
                break
        if split_pieces:
            worklist = split_pieces + worklist
        else:
            result.append(block)
    result.sort(key=lambda b: (b.q_start, b.q_end, b.target, b.strand))
    return result


def _all_clipped_rows_have_cigar(
    qlen: int,
    cut_brackets: Sequence[tuple[int, int]],
    all_rows: Sequence[tuple[int, int, bool]],
) -> bool:
    arm_ivs = arms(qlen, cut_brackets)
    for qs, qe, has_cigar in all_rows:
        if has_cigar:
            continue
        for arm in arm_ivs:
            l, r = max(qs, arm.start), min(qe, arm.end)
            if l < r and (l, r) != (qs, qe):
                return False
    return True


def discover_chimera_candidates(
    ds: str,
    paf_path: Path,
    primary_refs: Mapping[str, int],
    contig_lengths: Mapping[str, int],
    *,
    config: ChimeraConfig | None = None,
    parsed_paf: tuple[dict[str, list[PafHit]], dict[str, list[tuple[int, int, bool]]]] | None = None,
) -> tuple[list[CandidateJunction], list[SkippedCandidate]]:
    """Stage 1: Discover cross-chromosome and large-jump intra-chromosomal candidates from one PAF."""
    cfg = config or ChimeraConfig()
    min_intra_arm = cfg.min_arm_bp if cfg.min_intra_arm_bp is None else cfg.min_intra_arm_bp
    min_subblock = min(cfg.min_arm_bp, min_intra_arm, cfg.min_subblock_bp)
    trusted_by_contig, all_primary_spans = (
        parsed_paf
        if parsed_paf is not None
        else parse_dataset_paf(ds, paf_path, primary_refs, contig_lengths, keep_cigar=False)
    )

    candidates: list[CandidateJunction] = []
    skipped: list[SkippedCandidate] = []

    for contig in sorted(trusted_by_contig):
        hits = trusted_by_contig[contig]
        qlen = contig_lengths[contig]
        _, on_id = _primary_identity_for_contig(hits)
        min_id = max(0.0, on_id - cfg.max_identity_drop)
        blocks = _build_collinear_blocks(hits, min_identity=min_id, min_block_bp=min_subblock)
        nonredundant = (
            _filter_nonredundant_blocks(
                blocks,
                min_exclusive_fraction=cfg.min_exclusive_fraction,
            )
            if len(blocks) >= 2
            else []
        )
        if len(nonredundant) >= 2:
            nonredundant = _expose_embedded_foreign_blocks(
                nonredundant,
                max_boundary_tol_bp=cfg.max_bracket_bp,
            )

        raw_pairs: list[tuple[str, int, CollinearBlock, str, int, CollinearBlock, str]] = []
        if len(nonredundant) >= 2:
            chr_segments: list[list[CollinearBlock]] = []
            for blk in nonredundant:
                if chr_segments and chr_segments[-1][-1].target == blk.target:
                    chr_segments[-1].append(blk)
                else:
                    chr_segments.append([blk])

            major_arms: list[tuple[str, int, list[CollinearBlock]]] = []
            for seg in chr_segments:
                arm_cov = covered_bp(iv for b in seg for iv in b.q_ivs)
                if arm_cov >= cfg.min_arm_bp:
                    major_arms.append((seg[0].target, arm_cov, seg))

            for (lt, lcov, lseg), (rt, rcov, rseg) in zip(major_arms, major_arms[1:]):
                if lt == rt:
                    continue
                raw_pairs.append((lt, lcov, lseg[-1], rt, rcov, rseg[0], "translocation"))

            # Also inspect large-jump intra-chromosomal discontinuities within each chromosome run.
            for seg in chr_segments:
                if len(seg) < 2:
                    continue
                target = seg[0].target
                locus_clusters: list[list[CollinearBlock]] = [[seg[0]]]
                for blk in seg[1:]:
                    prev = locus_clusters[-1][-1]
                    if abs(blk.ref_at_q_start - prev.ref_at_q_end) >= cfg.min_intra_ref_jump_bp:
                        locus_clusters.append([blk])
                    else:
                        locus_clusters[-1].append(blk)
                if len(locus_clusters) < 2:
                    continue
                cluster_covs = [covered_bp(iv for b in cl for iv in b.q_ivs) for cl in locus_clusters]
                for (lcl, lcov), (rcl, rcov) in zip(
                    zip(locus_clusters, cluster_covs),
                    zip(locus_clusters[1:], cluster_covs[1:]),
                ):
                    if lcov < min_intra_arm or rcov < min_intra_arm:
                        continue
                    left_blk = lcl[-1]
                    right_blk = rcl[0]
                    if abs(right_blk.ref_at_q_start - left_blk.ref_at_q_end) < cfg.min_intra_ref_jump_bp:
                        continue
                    raw_pairs.append((target, lcov, left_blk, target, rcov, right_blk, "intra_rearrangement"))

        # Detect same-chromosome, same-strand internal large reference jumps (collapse/deletion)
        # without letting merge_collinear_blocks swallow >= 1 Mb reference skips into one block.
        collapse_blocks = _build_collinear_blocks(
            hits,
            min_identity=min_id,
            min_block_bp=cfg.internal_jump_min_block_bp,
            max_ref_skip_bp=cfg.internal_jump_min_ref_gap_bp,
        )
        if len(collapse_blocks) >= 2:
            collapse_nr = _filter_nonredundant_blocks(
                collapse_blocks,
                min_exclusive_fraction=cfg.min_exclusive_fraction,
            )
            existing_pair_idx: dict[tuple[str, str, int, str, str, int], int] = {
                (lt, lb.strand, lb.q_end, rt, rb.strand, rb.q_start): idx
                for idx, (lt, _, lb, rt, _, rb, _) in enumerate(raw_pairs)
            }
            for left_blk, right_blk in zip(collapse_nr, collapse_nr[1:]):
                if left_blk.target != right_blk.target or left_blk.strand != right_blk.strand:
                    continue
                if left_blk.q_cov < cfg.internal_jump_min_block_bp or right_blk.q_cov < cfg.internal_jump_min_block_bp:
                    continue
                q_gap = right_blk.q_start - left_blk.q_end
                if abs(q_gap) > cfg.internal_jump_max_q_gap_bp:
                    continue
                ref_gap = (
                    (right_blk.ref_at_q_start - left_blk.ref_at_q_end)
                    if left_blk.strand == "+"
                    else (left_blk.ref_at_q_end - right_blk.ref_at_q_start)
                )
                if ref_gap >= cfg.internal_jump_min_ref_gap_bp:
                    jump_kind = INTERNAL_COLLAPSE_KIND
                else:
                    left_lo = min(left_blk.ref_at_q_start, left_blk.ref_at_q_end)
                    left_hi = max(left_blk.ref_at_q_start, left_blk.ref_at_q_end)
                    right_lo = min(right_blk.ref_at_q_start, right_blk.ref_at_q_end)
                    right_hi = max(right_blk.ref_at_q_start, right_blk.ref_at_q_end)
                    inter_gap = max(0, max(left_lo, right_lo) - min(left_hi, right_hi))
                    if inter_gap < cfg.internal_jump_min_ref_gap_bp:
                        continue
                    jump_kind = INTRA_REARRANGEMENT_KIND
                pair_key = (
                    left_blk.target,
                    left_blk.strand,
                    left_blk.q_end,
                    right_blk.target,
                    right_blk.strand,
                    right_blk.q_start,
                )
                prior_idx = existing_pair_idx.get(pair_key)
                if prior_idx is not None:
                    lt, lcov, lb, rt, rcov, rb, _ = raw_pairs[prior_idx]
                    raw_pairs[prior_idx] = (lt, lcov, lb, rt, rcov, rb, jump_kind)
                else:
                    existing_pair_idx[pair_key] = len(raw_pairs)
                    raw_pairs.append(
                        (
                            left_blk.target,
                            left_blk.q_cov,
                            left_blk,
                            right_blk.target,
                            right_blk.q_cov,
                            right_blk,
                            jump_kind,
                        )
                    )

        if not raw_pairs:
            continue

        raw_pairs.sort(
            key=lambda row: (
                min(row[2].q_end, row[5].q_start),
                max(row[2].q_end, row[5].q_start),
                row[0],
                row[3],
            )
        )

        contig_cands: list[CandidateJunction] = []
        for lt, lcov, left_blk, rt, rcov, right_blk, kind in raw_pairs:
            left_edge = left_blk.q_end
            right_edge = right_blk.q_start
            a, b = sorted((left_edge, right_edge))
            bracket_bp = b - a
            if (
                kind == "translocation"
                and bracket_bp > cfg.max_bracket_bp
                and bracket_bp <= cfg.internal_jump_max_q_gap_bp
                and lcov >= cfg.min_arm_bp
                and rcov >= cfg.min_arm_bp
            ):
                kind = WIDE_TRANSLOCATION_KIND
            allow_wide = (
                kind in {INTERNAL_COLLAPSE_KIND, WIDE_TRANSLOCATION_KIND}
                or (
                    kind == INTRA_REARRANGEMENT_KIND
                    and abs(right_blk.ref_at_q_start - left_blk.ref_at_q_end)
                    >= cfg.internal_jump_min_ref_gap_bp
                )
            )
            max_bracket = cfg.internal_jump_max_q_gap_bp if allow_wide else cfg.max_bracket_bp
            if not (0 < a <= b < qlen):
                skipped.append(
                    SkippedCandidate(
                        dataset=ds,
                        contig=contig,
                        left_target=lt,
                        left_strand=left_blk.strand,
                        left_edge=left_edge,
                        left_arm_bp=lcov,
                        right_target=rt,
                        right_strand=right_blk.strand,
                        right_edge=right_edge,
                        right_arm_bp=rcov,
                        bracket_bp=bracket_bp,
                        reason="boundary_outside_source",
                    )
                )
                continue
            if bracket_bp > max_bracket:
                skipped.append(
                    SkippedCandidate(
                        dataset=ds,
                        contig=contig,
                        left_target=lt,
                        left_strand=left_blk.strand,
                        left_edge=left_edge,
                        left_arm_bp=lcov,
                        right_target=rt,
                        right_strand=right_blk.strand,
                        right_edge=right_edge,
                        right_arm_bp=rcov,
                        bracket_bp=bracket_bp,
                        reason="bracket_exceeds_limit",
                    )
                )
                continue
            if contig_cands and a <= contig_cands[-1].bracket[1]:
                skipped.append(
                    SkippedCandidate(
                        dataset=ds,
                        contig=contig,
                        left_target=lt,
                        left_strand=left_blk.strand,
                        left_edge=left_edge,
                        left_arm_bp=lcov,
                        right_target=rt,
                        right_strand=right_blk.strand,
                        right_edge=right_edge,
                        right_arm_bp=rcov,
                        bracket_bp=bracket_bp,
                        reason="overlapping_adjacent_bracket",
                    )
                )
                continue
            cand = CandidateJunction(
                dataset=ds,
                contig=contig,
                contig_length=qlen,
                left_target=lt,
                left_strand=left_blk.strand,
                left_edge=left_edge,
                left_ref_edge=left_blk.ref_at_q_end,
                left_arm_bp=lcov,
                right_target=rt,
                right_strand=right_blk.strand,
                right_edge=right_edge,
                right_ref_edge=right_blk.ref_at_q_start,
                right_arm_bp=rcov,
                primary_identity=on_id,
                kind=kind,
            )
            contig_cands.append(cand)

        if not contig_cands:
            continue
        brackets = [c.bracket for c in contig_cands]
        if not _all_clipped_rows_have_cigar(qlen, brackets, all_primary_spans.get(contig, ())):
            for c in contig_cands:
                skipped.append(
                    SkippedCandidate(
                        dataset=c.dataset,
                        contig=c.contig,
                        left_target=c.left_target,
                        left_strand=c.left_strand,
                        left_edge=c.left_edge,
                        left_arm_bp=c.left_arm_bp,
                        right_target=c.right_target,
                        right_strand=c.right_strand,
                        right_edge=c.right_edge,
                        right_arm_bp=c.right_arm_bp,
                        bracket_bp=c.bracket_bp,
                        reason="missing_cigar_for_clip",
                    )
                )
            continue
        candidates.extend(contig_cands)

    return candidates, skipped


# ---------------------------------------------------------------------------
# Stage 2: Independent Multi-Assembly Opposing Evidence & Translocation Veto
# ---------------------------------------------------------------------------


def _dataset_shares_junction(
    candidate: CandidateJunction,
    other_hits_by_contig: Mapping[str, list[PafHit]],
    cfg: ChimeraConfig,
) -> bool:
    """Return True if ANY contig in another dataset shares this cross-chromosome fusion."""
    min_shared = min(cfg.min_shared_arm_bp, max(1, candidate.left_arm_bp // 2), max(1, candidate.right_arm_bp // 2))
    target_set = {candidate.left_target, candidate.right_target}
    for _contig, hits in other_hits_by_contig.items():
        if not any(h.target == candidate.left_target for h in hits) or not any(
            h.target == candidate.right_target for h in hits
        ):
            continue
        _, on_id = _primary_identity_for_contig(hits)
        min_id = max(0.0, on_id - cfg.max_identity_drop)
        rel_hits = [h for h in hits if h.target in target_set]
        blocks = _build_collinear_blocks(
            rel_hits,
            min_identity=min_id,
            min_block_bp=min_shared,
            max_ref_skip_bp=cfg.internal_jump_min_ref_gap_bp if candidate.is_internal_collapse else None,
        )
        if len(blocks) < 2:
            continue
        if not candidate.is_intra_chromosomal:
            blocks = _expose_embedded_foreign_blocks(
                blocks,
                max_boundary_tol_bp=cfg.max_bracket_bp,
            )
        left_blocks = [b for b in blocks if b.target == candidate.left_target]
        right_blocks = [b for b in blocks if b.target == candidate.right_target]
        for lb in left_blocks:
            for rb in right_blocks:
                if lb is rb:
                    continue
                if (
                    lb.strand == candidate.left_strand
                    and rb.strand == candidate.right_strand
                    and abs(rb.q_start - lb.q_end) <= cfg.shared_q_gap_max_bp
                    and abs(lb.ref_at_q_end - candidate.left_ref_edge) <= cfg.shared_ref_tol_bp
                    and abs(rb.ref_at_q_start - candidate.right_ref_edge) <= cfg.shared_ref_tol_bp
                ):
                    return True
                if (
                    rb.strand == _flip_strand(candidate.right_strand)
                    and lb.strand == _flip_strand(candidate.left_strand)
                    and abs(lb.q_start - rb.q_end) <= cfg.shared_q_gap_max_bp
                    and abs(rb.ref_at_q_end - candidate.right_ref_edge) <= cfg.shared_ref_tol_bp
                    and abs(lb.ref_at_q_start - candidate.left_ref_edge) <= cfg.shared_ref_tol_bp
                ):
                    return True
    return False


def _best_opposing_contig_for_arm(
    target: str,
    ref_edge: int,
    other_target: str,
    other_ref_edge: int,
    other_hits_by_contig: Mapping[str, list[PafHit]],
    other_lengths: Mapping[str, int],
    cfg: ChimeraConfig,
    flank_cap: int = 50_000,
) -> tuple[str, int, int, int, int, int] | None:
    """Find best contig in an opposing dataset covering ``target`` near ``ref_edge``."""
    best_choice: tuple[tuple, tuple[str, int, int, int, int, int]] | None = None
    for contig in sorted(other_hits_by_contig):
        hits = other_hits_by_contig[contig]
        target_hits = [h for h in hits if h.target == target]
        if not target_hits:
            continue
        _, on_id = _primary_identity_for_contig(hits)
        min_id = max(0.0, on_id - cfg.max_identity_drop)
        good_target_hits = [h for h in target_hits if h.al == 0 or h.identity >= min_id]
        if not good_target_hits:
            continue

        blocks = _build_collinear_blocks(
            good_target_hits,
            min_identity=min_id,
            min_block_bp=cfg.min_witness_arm_bp,
        )
        if not blocks:
            continue

        if target != other_target:
            other_chr_hits = [h for h in hits if h.target == other_target and (h.al == 0 or h.identity >= min_id)]
            if other_chr_hits:
                other_blocks = _build_collinear_blocks(
                    other_chr_hits,
                    min_identity=min_id,
                    min_block_bp=cfg.min_witness_arm_bp,
                )
                if any(
                    b.r_start - cfg.shared_ref_tol_bp <= other_ref_edge <= b.r_end + cfg.shared_ref_tol_bp
                    for b in other_blocks
                ):
                    continue

        best_blk: CollinearBlock | None = None
        best_blk_key: tuple | None = None
        for blk in blocks:
            if blk.r_start <= ref_edge <= blk.r_end:
                dist = 0
                span_margin = min(ref_edge - blk.r_start, blk.r_end - ref_edge)
            else:
                dist = min(abs(ref_edge - blk.r_start), abs(ref_edge - blk.r_end))
                span_margin = 0
            if dist > cfg.witness_ref_tol_bp:
                continue
            key = (
                1 if span_margin > 0 else 0,
                min(span_margin, flank_cap),
                -dist,
                blk.q_cov,
            )
            if best_blk_key is None or key > best_blk_key:
                best_blk_key = key
                best_blk = blk

        if best_blk is None:
            continue

        axis_hits = [h for h in good_target_hits if h.strand == best_blk.strand]
        covering = [h for h in axis_hits if h.rs <= ref_edge <= h.re]
        if covering:
            anchor_hit = max(covering, key=lambda h: (min(ref_edge - h.rs, h.re - ref_edge), h.qe - h.qs))
            q_pos = _project_ref_to_query(anchor_hit, ref_edge)
            dist = 0
            span_margin = min(ref_edge - best_blk.r_start, best_blk.r_end - ref_edge)
        else:
            anchor_hit = min(
                axis_hits,
                key=lambda h: (min(abs(ref_edge - h.rs), abs(ref_edge - h.re)), -(h.qe - h.qs)),
            )
            q_pos = _project_ref_to_query(anchor_hit, ref_edge)
            dist = min(abs(ref_edge - best_blk.r_start), abs(ref_edge - best_blk.r_end))
            span_margin = 0 if dist > 0 else min(ref_edge - best_blk.r_start, best_blk.r_end - ref_edge)

        ctg_len = other_lengths[contig]
        q_pos = max(0, min(ctg_len, q_pos))
        if target == other_target and any(
            ob is not best_blk
            and ob.r_start - cfg.shared_ref_tol_bp <= other_ref_edge <= ob.r_end + cfg.shared_ref_tol_bp
            and ob.q_start - cfg.shared_q_gap_max_bp <= q_pos <= ob.q_end + cfg.shared_q_gap_max_bp
            for ob in blocks
        ):
            continue
        rank_key = (
            1 if span_margin > 0 else 0,
            min(span_margin, flank_cap),
            -dist,
            best_blk.q_cov,
            ctg_len,
            contig,
        )
        payload = (contig, q_pos, ctg_len, span_margin, dist, best_blk.q_cov)
        if best_choice is None or rank_key > best_choice[0]:
            best_choice = (rank_key, payload)

    return best_choice[1] if best_choice is not None else None


def _dataset_skipped_ref_coverage(
    target: str,
    skip_lo: int,
    skip_hi: int,
    other_hits_by_contig: Mapping[str, list[PafHit]],
    cfg: ChimeraConfig,
) -> int:
    """Measure reference bp in ``[skip_lo, skip_hi)`` covered by trusted good-identity hits."""
    spans: list[tuple[int, int]] = []
    for hits in other_hits_by_contig.values():
        target_hits = [h for h in hits if h.target == target]
        if not target_hits:
            continue
        _, on_id = _primary_identity_for_contig(hits)
        min_id = max(0.0, on_id - cfg.max_identity_drop)
        for h in target_hits:
            if h.al > 0 and h.identity < min_id:
                continue
            lo = max(h.rs, skip_lo)
            hi = min(h.re, skip_hi)
            if lo < hi:
                spans.append((lo, hi))
    return covered_bp(spans)


def assess_opposing_assemblies(
    candidate: CandidateJunction,
    *,
    dataset_methods: Mapping[str, str],
    dataset_hits: Mapping[str, Mapping[str, list[PafHit]]],
    dataset_lengths: Mapping[str, Mapping[str, int]],
    fasta_hashes: Mapping[str, str] | None = None,
    config: ChimeraConfig | None = None,
    flank_cap: int = 50_000,
) -> OpposingAssessment:
    """Stage 2: Check independent datasets for shared translocations vs opposing contigs."""
    cfg = config or ChimeraConfig()
    cand_ds = candidate.dataset
    cand_method = dataset_methods[cand_ds]
    cand_hash = fasta_hashes.get(cand_ds) if fasta_hashes else None

    shared_datasets: list[str] = []
    witnesses_by_method: dict[str, tuple[tuple, OpposingWitness]] = {}

    for other_ds in sorted(dataset_hits):
        if other_ds == cand_ds:
            continue
        other_hash = fasta_hashes.get(other_ds) if fasta_hashes else None
        if cand_hash is not None and other_hash is not None and other_hash == cand_hash:
            continue
        other_method = dataset_methods[other_ds]
        if other_method == cand_method:
            continue

        other_hits = dataset_hits[other_ds]
        if _dataset_shares_junction(candidate, other_hits, cfg):
            shared_datasets.append(other_ds)
            continue

        skipped_cov_bp: int | None = None
        if candidate.is_internal_collapse or (
            candidate.is_intra_rearrangement and candidate.bracket_bp > cfg.max_bracket_bp
        ):
            skip_iv = candidate.skipped_ref_interval
            if skip_iv is None:
                continue
            skip_lo, skip_hi = skip_iv
            skip_len = skip_hi - skip_lo
            skipped_cov_bp = _dataset_skipped_ref_coverage(
                candidate.left_target,
                skip_lo,
                skip_hi,
                other_hits,
                cfg,
            )
            if (
                skipped_cov_bp < cfg.internal_jump_min_opposing_ref_bp
                and skipped_cov_bp < skip_len * cfg.internal_jump_min_opposing_ref_frac
            ):
                continue

        left_hit = _best_opposing_contig_for_arm(
            candidate.left_target,
            candidate.left_ref_edge,
            candidate.right_target,
            candidate.right_ref_edge,
            other_hits,
            dataset_lengths[other_ds],
            cfg,
            flank_cap=flank_cap,
        )
        right_hit = _best_opposing_contig_for_arm(
            candidate.right_target,
            candidate.right_ref_edge,
            candidate.left_target,
            candidate.left_ref_edge,
            other_hits,
            dataset_lengths[other_ds],
            cfg,
            flank_cap=flank_cap,
        )
        if left_hit is None or right_hit is None:
            continue
        l_ctg, l_qpos, l_len, l_margin, l_dist, l_bp = left_hit
        r_ctg, r_qpos, r_len, r_margin, r_dist, r_bp = right_hit
        collinear_sep: int | None = None
        if l_ctg == r_ctg:
            if not candidate.is_intra_chromosomal:
                shared_datasets.append(other_ds)
                continue
            sep = abs(l_qpos - r_qpos)
            if sep < cfg.min_same_contig_witness_sep_bp or sep <= cfg.shared_q_gap_max_bp:
                shared_datasets.append(other_ds)
                continue
            collinear_sep = sep

        witness = OpposingWitness(
            dataset=other_ds,
            method=other_method,
            left_contig=l_ctg,
            right_contig=r_ctg,
            left_q_pos=l_qpos,
            right_q_pos=r_qpos,
            left_contig_len=l_len,
            right_contig_len=r_len,
            left_span_margin_bp=l_margin,
            right_span_margin_bp=r_margin,
            left_dist_bp=l_dist,
            right_dist_bp=r_dist,
            left_arm_bp=l_bp,
            right_arm_bp=r_bp,
            collinear_separation_bp=collinear_sep,
            skipped_ref_cov_bp=skipped_cov_bp,
        )
        score_key = (
            min(min(l_margin, flank_cap), min(r_margin, flank_cap)),
            min(l_margin, flank_cap) + min(r_margin, flank_cap),
            -(l_dist + r_dist),
            l_bp + r_bp,
            other_ds,
        )
        prior = witnesses_by_method.get(other_method)
        if prior is None or score_key > prior[0]:
            witnesses_by_method[other_method] = (score_key, witness)

    ordered_witnesses = tuple(
        witness
        for _, witness in sorted(
            witnesses_by_method.values(),
            key=lambda pair: (pair[1].dataset, pair[1].method),
        )
    )
    return OpposingAssessment(
        candidate=candidate,
        candidate_method=cand_method,
        shared_junction=bool(shared_datasets),
        shared_datasets=tuple(sorted(set(shared_datasets))),
        opposing_witnesses=ordered_witnesses,
    )


def read_evidence_eligible(candidate: CandidateJunction, config: ChimeraConfig | None = None) -> bool:
    """Cross-chromosome junction with two large arms: raw reads must decide it.

    Stage 1 only builds such pairs from ``major_arms`` whose covered arm bases already
    reached ``min_arm_bp``; this predicate re-states the same bound explicitly (along
    with geometric contig bounds and the bracket limit) so the certificate producer and
    the independent ``q0_breakpoints.review()`` validator share one definition.
    """
    cfg = config or ChimeraConfig()
    arm_floor = max(cfg.min_arm_bp, MIN_READ_EVIDENCE_ARM_BP)
    max_bracket = min(cfg.max_bracket_bp, MAX_BRACKET_BP)
    return (
        not candidate.is_intra_chromosomal
        and not candidate.is_wide_bracket
        and candidate.left_arm_bp >= arm_floor
        and candidate.right_arm_bp >= arm_floor
        and candidate.left_arm_bp <= candidate.left_edge
        and candidate.right_arm_bp <= candidate.contig_length - candidate.right_edge
        and candidate.bracket_bp <= max_bracket
    )


def select_proposed_parent_assessments(
    assessments: Sequence[OpposingAssessment],
    config: ChimeraConfig | None = None,
    *,
    read_first: bool = False,
) -> list[OpposingAssessment]:
    """Select candidate switches requiring Stage 3 read assay.

    When ``read_first=True`` (raw HiFi/ONT reads were supplied), every Stage 1
    candidate proceeds to Stage 3 raw-read verification so reads—not shared-assembly
    heuristics—adjudicate the junction. When ``read_first=False`` (no raw reads or
    DS-only selection), Stage 2 opposing consensus and large-arm cross-chromosome
    eligibility gate selection.
    """
    if read_first:
        return list(assessments)
    proposed_cross_parents = {
        (a.candidate.dataset, a.candidate.contig)
        for a in assessments
        if not a.candidate.is_intra_chromosomal
        and (a.has_opposing_consensus or read_evidence_eligible(a.candidate, config))
    }
    selected = [
        a
        for a in assessments
        if (
            (not a.candidate.is_intra_chromosomal and (a.candidate.dataset, a.candidate.contig) in proposed_cross_parents)
            or (a.candidate.is_intra_chromosomal and a.has_opposing_consensus)
        )
    ]
    return selected


# ---------------------------------------------------------------------------
# Stage 3: Bounded Single-Pass Streaming Raw-Read Junction Assay
# ---------------------------------------------------------------------------


def _select_best_alt_witness(
    witnesses: Sequence[OpposingWitness],
    side: str,
    flank_bp: int,
) -> OpposingWitness | None:
    if not witnesses:
        return None
    if side == "left":
        return max(
            witnesses,
            key=lambda w: (
                1 if w.left_span_margin_bp > 0 else 0,
                min(w.left_span_margin_bp, flank_bp),
                min(w.left_q_pos, w.left_contig_len - w.left_q_pos, flank_bp),
                -w.left_dist_bp,
                w.left_arm_bp,
                w.dataset,
            ),
        )
    return max(
        witnesses,
        key=lambda w: (
            1 if w.right_span_margin_bp > 0 else 0,
            min(w.right_span_margin_bp, flank_bp),
            min(w.right_q_pos, w.right_contig_len - w.right_q_pos, flank_bp),
            -w.right_dist_bp,
            w.right_arm_bp,
            w.dataset,
        ),
    )


def _kmer_cross_overlap(kmers_a: set[str], kmers_b: set[str]) -> float:
    denom = min(len(kmers_a), len(kmers_b))
    return (len(kmers_a & kmers_b) / denom) if denom > 0 else 1.0


def _iter_outward_cis_controls(
    cand: CandidateJunction,
    side: str,
    *,
    arm_bound: int,
    cfg: AssayConfig,
    sequences: Mapping[tuple[str, str], object] | None,
    fasta_paths: Mapping[str, Path],
    fai_paths: Mapping[str, Path | None] | None,
    fai_cache: dict[Path, dict[str, _FaiEntry]],
):
    """Yield ``(offset, window_seq, local_midpoint, core_kmers)`` stepping outward along an arm."""
    a, b = cand.bracket
    step = max(1, int(cfg.outward_control_step_bp))
    max_dist = int(cfg.outward_control_max_dist_bp)
    if max_dist < step:
        return
    win_bp = max(
        2 * cfg.min_anchor_bp,
        min(int(cfg.outward_control_window_bp), 2 * int(cfg.flank_bp)),
    )
    wide = cand.bracket_bp > MAX_BRACKET_BP
    if wide:
        win_bp = max(2 * cfg.min_anchor_bp, cfg.outward_control_window_bp,
                     min(2 * (cand.bracket_bp + cfg.wide_bracket_flank_margin_bp), 150_000))
    half_win = win_bp // 2
    min_half = max(cfg.complexity_k, cfg.min_anchor_bp)

    if wide and half_win > step:
        # Place wide-bracket control sites at least half_win away from the breakpoint
        # first so >=min_capable_len reads can span the control midpoint cleanly without
        # colliding with the chimera breakpoint itself; fall back to closer offsets on
        # shorter arms.
        first_centered = ((half_win + step - 1) // step) * step
        offsets = list(range(first_centered, max_dist + 1, step)) + list(
            range(step, min(first_centered, max_dist + 1), step)
        )
    else:
        offsets = list(range(step, max_dist + 1, step))

    for offset in offsets:
        if side == "left":
            center = a - offset
            if center - arm_bound < min_half:
                continue
            lo, hi = arm_bound, a
        else:
            center = b + offset
            if arm_bound - center < min_half:
                continue
            lo, hi = b, arm_bound
        if wide:
            # Slide the window, not the control site: keep the full runway where
            # the arm allows, without crossing this or a neighbouring bracket.
            w_start = max(lo, min(center - half_win, hi - win_bp))
            w_end = min(hi, w_start + win_bp)
        else:
            w_start, w_end = max(lo, center - half_win), min(hi, center + half_win)

        local_mid = center - w_start
        if local_mid < min_half or (w_end - center) < min_half:
            continue

        w_seq = _slice_sequence(
            cand.dataset,
            cand.contig,
            w_start,
            w_end,
            sequences=sequences,
            fasta_paths=fasta_paths,
            fai_paths=fai_paths,
            fai_cache=fai_cache,
        )
        if len(w_seq) != (w_end - w_start):
            continue

        left_sh_len = min(cfg.shoulder_bp, local_mid)
        right_sh_len = min(cfg.shoulder_bp, len(w_seq) - local_mid)
        if left_sh_len < min_half or right_sh_len < min_half:
            continue
        l_comp, l_valid, l_kmers = _shoulder_kmer_profile(
            w_seq[local_mid - left_sh_len : local_mid], cfg.complexity_k
        )
        r_comp, r_valid, r_kmers = _shoulder_kmer_profile(
            w_seq[local_mid : local_mid + right_sh_len], cfg.complexity_k
        )
        if (
            l_valid >= cfg.min_shoulder_valid_fraction
            and r_valid >= cfg.min_shoulder_valid_fraction
            and l_comp >= cfg.outward_control_min_complexity
            and r_comp >= cfg.outward_control_min_complexity
        ):
            yield offset, w_seq, local_mid, (l_kmers | r_kmers)


def _find_outward_cis_control(
    cand: CandidateJunction,
    side: str,
    *,
    arm_bound: int,
    cfg: AssayConfig,
    sequences: Mapping[tuple[str, str], object] | None,
    fasta_paths: Mapping[str, Path],
    fai_paths: Mapping[str, Path | None] | None,
    fai_cache: dict[Path, dict[str, _FaiEntry]],
    centers=None,
) -> tuple[str, int] | None:
    """Step outward along the same contig arm to locate a unique cis-control window.

    Bounded by ``cfg.outward_control_max_dist_bp`` and ``arm_bound`` (contig end or
    nearest neighbouring candidate bracket on the same contig). Returns
    ``(window_seq, local_midpoint)`` or ``None`` if no unique window is found.
    """
    for _offset, w_seq, local_mid, _core_kmers in _iter_outward_cis_controls(
        cand,
        side,
        arm_bound=arm_bound,
        cfg=cfg,
        sequences=sequences,
        fasta_paths=fasta_paths,
        fai_paths=fai_paths,
        fai_cache=fai_cache,
    ):
        if centers is not None:
            centers[side] = cand.bracket[0]-_offset if side == "left" else cand.bracket[1]+_offset
        return w_seq, local_mid
    return None


def _find_nonhomologous_outward_cis_controls(
    cand: CandidateJunction,
    *,
    left_bound: int,
    right_bound: int,
    cfg: AssayConfig,
    sequences: Mapping[tuple[str, str], object] | None,
    fasta_paths: Mapping[str, Path],
    fai_paths: Mapping[str, Path | None] | None,
    fai_cache: dict[Path, dict[str, _FaiEntry]],
    centers=None,
) -> tuple[tuple[str, int], tuple[str, int]] | None:
    """Find the closest pair of unique, mutually non-homologous outward cis-controls.

    Rescues wide-bracket misjoins flanked by a local repeat block (e.g.
    ``homologous_repeat_shoulders``) while keeping true tandem/homologous repeat
    arrays strictly blocked by verifying ``cross_overlap < max_cross_shoulder_overlap``
    between the outward left and right control windows.
    """
    left_cands = list(
        _iter_outward_cis_controls(
            cand,
            "left",
            arm_bound=left_bound,
            cfg=cfg,
            sequences=sequences,
            fasta_paths=fasta_paths,
            fai_paths=fai_paths,
            fai_cache=fai_cache,
        )
    )
    if not left_cands:
        return None
    right_cands = list(
        _iter_outward_cis_controls(
            cand,
            "right",
            arm_bound=right_bound,
            cfg=cfg,
            sequences=sequences,
            fasta_paths=fasta_paths,
            fai_paths=fai_paths,
            fai_cache=fai_cache,
        )
    )
    if not right_cands:
        return None

    pairs = [
        (
            (0 if min(l_mid, len(l_seq) - l_mid) >= (len(l_seq) // 2 - 1) else 1)
            + (0 if min(r_mid, len(r_seq) - r_mid) >= (len(r_seq) // 2 - 1) else 1),
            l_off + r_off,
            max(l_off, r_off),
            l_off,
            r_off,
            l_idx,
            r_idx,
        )
        for l_idx, (l_off, l_seq, l_mid, _lk) in enumerate(left_cands)
        for r_idx, (r_off, r_seq, r_mid, _rk) in enumerate(right_cands)
    ]
    pairs.sort()
    for _uncentered, _sum_off, _max_off, _l_off, _r_off, l_idx, r_idx in pairs:
        _lo, l_seq, l_mid, l_kmers = left_cands[l_idx]
        _ro, r_seq, r_mid, r_kmers = right_cands[r_idx]
        if _kmer_cross_overlap(l_kmers, r_kmers) < cfg.max_cross_shoulder_overlap:
            if centers is not None:
                centers.update(left=cand.bracket[0]-_lo, right=cand.bracket[1]+_ro)
            return (l_seq, l_mid), (r_seq, r_mid)
    return None


def build_local_assay_targets(
    assessments: Sequence[OpposingAssessment],
    target_fasta: Path,
    *,
    fasta_paths: Mapping[str, Path],
    fai_paths: Mapping[str, Path | None] | None = None,
    sequences: Mapping[tuple[str, str], object] | None = None,
    assay_config: AssayConfig | None = None,
) -> list[TargetSpec]:
    """Extract compact junction and opposing-arm flank windows into one local target FASTA.

    Applies Layer 1 of the repeat circuit breaker: candidates whose flanking shoulders
    lack unique sequence complexity are NOT written into ``target_fasta`` (preventing
    minimap2 satellite stalls) and are marked with ``pre_breaker_reason``.
    For wide-bracket candidates (``internal_collapse_deletion``, ``intra_rearrangement``,
    ``wide_bracket_translocation``) whose proximal shoulder hits a local repeat block
    (``low_complexity_repeat_flank`` or ``homologous_repeat_shoulders``), probes outward
    along the contig arm(s) for unique cis-control window(s) (``cand{idx}__ctrlL`` /
    ``cand{idx}__ctrlR``); homologous-shoulder rescue requires unique outward controls on
    BOTH arms that are verified mutually non-homologous.
    """
    cfg = assay_config or AssayConfig()
    flank = cfg.flank_bp
    fai_cache: dict[Path, dict[str, _FaiEntry]] = {}
    specs: list[TargetSpec] = []
    target_fasta.parent.mkdir(parents=True, exist_ok=True)

    brackets_by_contig: dict[tuple[str, str], list[tuple[int, int, int]]] = defaultdict(list)
    for idx, assessment in enumerate(assessments):
        cand = assessment.candidate
        ca, cb = cand.bracket
        brackets_by_contig[(cand.dataset, cand.contig)].append((idx, ca, cb))

    with target_fasta.open("w", encoding="utf-8", newline="") as out:
        for idx, assessment in enumerate(assessments):
            cand = assessment.candidate
            a, b = cand.bracket
            junc_flank = flank
            if cand.bracket_bp > MAX_BRACKET_BP:
                # Cap extra runway for span-capable reads, not the configured base flank.
                extra_runway = min(cand.bracket_bp + cfg.wide_bracket_flank_margin_bp,
                                   cfg.wide_bracket_max_flank_bp)
                junc_flank = max(flank, extra_runway)
            j_start = max(0, a - junc_flank)
            j_end = min(cand.contig_length, b + junc_flank)
            j_seq = _slice_sequence(
                cand.dataset,
                cand.contig,
                j_start,
                j_end,
                sequences=sequences,
                fasta_paths=fasta_paths,
                fai_paths=fai_paths,
                fai_cache=fai_cache,
            )
            local_a = a - j_start
            local_b = b - j_start
            junc_id = f"cand{idx}__junc"

            l_comp, r_comp, x_ovl, pre_reason = assess_flank_uniqueness(j_seq, local_a, local_b, cfg)
            ctrl_left_id: str | None = None
            ctrl_left_len = 0
            local_ctrl_left = 0
            ctrl_left_seq: str | None = None
            ctrl_right_id: str | None = None
            ctrl_right_len = 0
            local_ctrl_right = 0
            ctrl_right_seq: str | None = None
            centers = {}
            outward_control_rescued = False

            if cand.is_wide_bracket and pre_reason in {
                None,
                "low_complexity_repeat_flank",
                "homologous_repeat_shoulders",
            }:
                same_ctg = brackets_by_contig[(cand.dataset, cand.contig)]
                left_bound = max((ob for j, _oa, ob in same_ctg if j != idx and ob <= a), default=0)
                right_bound = min(
                    (oa for j, oa, _ob in same_ctg if j != idx and oa >= b),
                    default=cand.contig_length,
                )
                if pre_reason == "homologous_repeat_shoulders" or (
                    pre_reason == "low_complexity_repeat_flank"
                    and x_ovl >= cfg.max_cross_shoulder_overlap
                ):
                    pair = _find_nonhomologous_outward_cis_controls(
                        cand,
                        left_bound=left_bound,
                        right_bound=right_bound,
                        cfg=cfg,
                        sequences=sequences,
                        fasta_paths=fasta_paths,
                        fai_paths=fai_paths,
                        fai_cache=fai_cache, centers=centers,
                    )
                    if pair is not None:
                        (ctrl_left_seq, local_ctrl_left), (ctrl_right_seq, local_ctrl_right) = pair
                        ctrl_left_id = f"cand{idx}__ctrlL"
                        ctrl_left_len = len(ctrl_left_seq)
                        ctrl_right_id = f"cand{idx}__ctrlR"
                        ctrl_right_len = len(ctrl_right_seq)
                        pre_reason = None
                        outward_control_rescued = True
                elif x_ovl < cfg.max_cross_shoulder_overlap and (
                    pre_reason == "low_complexity_repeat_flank"
                    or (pre_reason is None and cand.bracket_bp > MAX_BRACKET_BP)
                ):
                    is_rescue = pre_reason == "low_complexity_repeat_flank"
                    need_left = (l_comp < cfg.min_shoulder_complexity) if is_rescue else True
                    need_right = (r_comp < cfg.min_shoulder_complexity) if is_rescue else True
                    rescued = True
                    if need_left:
                        found_l = _find_outward_cis_control(
                            cand,
                            "left",
                            arm_bound=left_bound,
                            cfg=cfg,
                            sequences=sequences,
                            fasta_paths=fasta_paths,
                            fai_paths=fai_paths,
                            fai_cache=fai_cache, centers=centers,
                        )
                        if found_l is None:
                            if is_rescue:
                                rescued = False
                        else:
                            ctrl_left_seq, local_ctrl_left = found_l
                            ctrl_left_id = f"cand{idx}__ctrlL"
                            ctrl_left_len = len(ctrl_left_seq)
                    if rescued and need_right:
                        found_r = _find_outward_cis_control(
                            cand,
                            "right",
                            arm_bound=right_bound,
                            cfg=cfg,
                            sequences=sequences,
                            fasta_paths=fasta_paths,
                            fai_paths=fai_paths,
                            fai_cache=fai_cache, centers=centers,
                        )
                        if found_r is None:
                            if is_rescue:
                                rescued = False
                        else:
                            ctrl_right_seq, local_ctrl_right = found_r
                            ctrl_right_id = f"cand{idx}__ctrlR"
                            ctrl_right_len = len(ctrl_right_seq)
                    if is_rescue:
                        if rescued:
                            pre_reason = None
                            outward_control_rescued = True
                        else:
                            ctrl_left_id = None
                            ctrl_left_len = 0
                            local_ctrl_left = 0
                            ctrl_left_seq = None
                            ctrl_right_id = None
                            ctrl_right_len = 0
                            local_ctrl_right = 0
                            ctrl_right_seq = None

            if pre_reason is not None:
                specs.append(
                    TargetSpec(
                        candidate_index=idx,
                        junc_id=junc_id,
                        junc_len=len(j_seq),
                        local_a=local_a,
                        local_b=local_b,
                        alt_left_id=None,
                        alt_left_len=0,
                        local_alt_left=0,
                        alt_left_source=None,
                        alt_right_id=None,
                        alt_right_len=0,
                        local_alt_right=0,
                        alt_right_source=None,
                        left_shoulder_complexity=l_comp,
                        right_shoulder_complexity=r_comp,
                        cross_shoulder_overlap=x_ovl,
                        pre_breaker_reason=pre_reason,
                    )
                )
                continue

            out.write(f">{junc_id}\n")
            for pos in range(0, len(j_seq), 80):
                out.write(j_seq[pos : pos + 80] + "\n")

            if ctrl_left_id and ctrl_left_seq:
                out.write(f">{ctrl_left_id}\n")
                for pos in range(0, len(ctrl_left_seq), 80):
                    out.write(ctrl_left_seq[pos : pos + 80] + "\n")

            if ctrl_right_id and ctrl_right_seq:
                out.write(f">{ctrl_right_id}\n")
                for pos in range(0, len(ctrl_right_seq), 80):
                    out.write(ctrl_right_seq[pos : pos + 80] + "\n")

            alt_left_id: str | None = None
            alt_left_len = 0
            local_alt_left = 0
            alt_left_source: tuple[str, str, int] | None = None
            best_left = _select_best_alt_witness(assessment.opposing_witnesses, "left", flank)
            if best_left is not None:
                al_start = max(0, best_left.left_q_pos - flank)
                al_end = min(best_left.left_contig_len, best_left.left_q_pos + flank)
                al_seq = _slice_sequence(
                    best_left.dataset,
                    best_left.left_contig,
                    al_start,
                    al_end,
                    sequences=sequences,
                    fasta_paths=fasta_paths,
                    fai_paths=fai_paths,
                    fai_cache=fai_cache,
                )
                if al_seq:
                    alt_left_id = f"cand{idx}__altL"
                    alt_left_len = len(al_seq)
                    local_alt_left = best_left.left_q_pos - al_start
                    alt_left_source = (best_left.dataset, best_left.left_contig, best_left.left_q_pos)
                    out.write(f">{alt_left_id}\n")
                    for pos in range(0, len(al_seq), 80):
                        out.write(al_seq[pos : pos + 80] + "\n")

            alt_right_id: str | None = None
            alt_right_len = 0
            local_alt_right = 0
            alt_right_source: tuple[str, str, int] | None = None
            best_right = _select_best_alt_witness(assessment.opposing_witnesses, "right", flank)
            if best_right is not None:
                ar_start = max(0, best_right.right_q_pos - flank)
                ar_end = min(best_right.right_contig_len, best_right.right_q_pos + flank)
                ar_seq = _slice_sequence(
                    best_right.dataset,
                    best_right.right_contig,
                    ar_start,
                    ar_end,
                    sequences=sequences,
                    fasta_paths=fasta_paths,
                    fai_paths=fai_paths,
                    fai_cache=fai_cache,
                )
                if ar_seq:
                    alt_right_id = f"cand{idx}__altR"
                    alt_right_len = len(ar_seq)
                    local_alt_right = best_right.right_q_pos - ar_start
                    alt_right_source = (best_right.dataset, best_right.right_contig, best_right.right_q_pos)
                    out.write(f">{alt_right_id}\n")
                    for pos in range(0, len(ar_seq), 80):
                        out.write(ar_seq[pos : pos + 80] + "\n")

            specs.append(
                TargetSpec(
                    candidate_index=idx,
                    junc_id=junc_id,
                    junc_len=len(j_seq),
                    local_a=local_a,
                    local_b=local_b,
                    alt_left_id=alt_left_id,
                    alt_left_len=alt_left_len,
                    local_alt_left=local_alt_left,
                    alt_left_source=alt_left_source,
                    alt_right_id=alt_right_id,
                    alt_right_len=alt_right_len,
                    local_alt_right=local_alt_right,
                    alt_right_source=alt_right_source,
                    left_shoulder_complexity=l_comp,
                    right_shoulder_complexity=r_comp,
                    cross_shoulder_overlap=x_ovl,
                    pre_breaker_reason=None,
                    ctrl_left_id=ctrl_left_id,
                    ctrl_left_len=ctrl_left_len,
                    local_ctrl_left=local_ctrl_left,
                    ctrl_right_id=ctrl_right_id,
                    ctrl_right_len=ctrl_right_len,
                    local_ctrl_right=local_ctrl_right,
                    outward_control_rescued=outward_control_rescued,
                    source_start=j_start, outward_left=centers.get("left"), outward_right=centers.get("right"),
                )
            )
    return specs


def infer_read_preset(read_path: Path, requested: str = "auto") -> str:
    if requested in {"map-hifi", "map-ont"}:
        return requested
    lowered = read_path.name.lower()
    if re.search(r"(?:^|[._\-])(?:ont|nanopore|ul)(?=$|[._\-])", lowered):
        return "map-ont"
    return "map-hifi"


def _unexplained_clips(aln: ReadAlignment, edge_slack_bp: int) -> tuple[int, int]:
    """Return unexplained (target_left_clip, target_right_clip) in read bases."""
    if aln.strand == "+":
        left_clip = aln.qs if aln.ts > edge_slack_bp else 0
        right_clip = (aln.qlen - aln.qe) if (aln.tlen - aln.te) > edge_slack_bp else 0
    else:
        left_clip = (aln.qlen - aln.qe) if aln.ts > edge_slack_bp else 0
        right_clip = aln.qs if (aln.tlen - aln.te) > edge_slack_bp else 0
    return left_clip, right_clip


def _clip_ok(aln: ReadAlignment, max_clip_fraction: float, edge_slack_bp: int) -> bool:
    lclip, rclip = _unexplained_clips(aln, edge_slack_bp)
    budget = max(edge_slack_bp, int(round(max_clip_fraction * aln.qlen)))
    return (lclip + rclip) <= budget


def _proximal_control_points(spec: TargetSpec, cfg: AssayConfig) -> tuple[int | None, int | None]:
    """Compute proximal left/right control positions on ``spec.junc_id``."""
    anchor = cfg.min_anchor_bp
    ctrl_l: int | None = None
    if spec.local_a >= 2 * anchor:
        ctrl_l = max(
            anchor,
            min(spec.local_a - anchor, spec.local_a - min(cfg.control_offset_bp, spec.local_a // 2)),
        )
    ctrl_r: int | None = None
    right_space = spec.junc_len - spec.local_b
    if right_space >= 2 * anchor:
        ctrl_r = spec.local_b + max(
            anchor,
            min(right_space - anchor, min(cfg.control_offset_bp, right_space // 2)),
        )
    return ctrl_l, ctrl_r


def _is_locus_relevant_hit(
    aln: ReadAlignment,
    spec: TargetSpec | None,
    *,
    min_al: int,
    min_identity: float,
    cfg: AssayConfig,
    is_ont: bool = False,
    pair_shifted_ok: bool = False,
) -> bool:
    """Filter out off-locus TE fragments and non-scoring flank hits before saturation capping."""
    if aln.al < min_al or aln.identity < min_identity:
        return False
    if (
        spec is not None
        and aln.target_id == spec.junc_id
        and (spec.local_b - spec.local_a) > 2 * cfg.breakpoint_clip_tol_bp
        and aln.ts > spec.local_a + cfg.breakpoint_clip_tol_bp
        and aln.te < spec.local_b - cfg.breakpoint_clip_tol_bp
    ):
        # Strictly interior repeat-pocket alignment cannot span or control either arm.
        return False
    if spec is not None:
        anchor = cfg.min_anchor_bp
        bracket_bp = spec.local_b - spec.local_a
        min_capable_len = bracket_bp + 2 * anchor
        tol = cfg.breakpoint_clip_tol_bp
        if spec.ctrl_left_id and aln.target_id == spec.ctrl_left_id:
            if not (
                aln.qlen >= min_capable_len
                and aln.ts <= spec.local_ctrl_left - anchor
                and aln.te >= spec.local_ctrl_left + anchor
            ):
                return False
        elif spec.ctrl_right_id and aln.target_id == spec.ctrl_right_id:
            if not (
                aln.qlen >= min_capable_len
                and aln.ts <= spec.local_ctrl_right - anchor
                and aln.te >= spec.local_ctrl_right + anchor
            ):
                return False
        elif aln.target_id == spec.junc_id:
            if pair_shifted_ok:
                # Clipped junc hit paired with a winning shifted_span alt hit must be
                # kept so score_junction_alignments sees best_junc_nm >= anchor.
                return True
            ctrl_l, ctrl_r = _proximal_control_points(spec, cfg)
            near_junction = aln.ts <= spec.local_b + tol and aln.te >= spec.local_a - tol
            on_ctrl_l = (
                ctrl_l is not None
                and aln.qlen >= min_capable_len
                and aln.ts <= ctrl_l - anchor
                and aln.te >= ctrl_l + anchor
                and aln.te <= spec.local_b + tol
            )
            on_ctrl_r = (
                ctrl_r is not None
                and aln.qlen >= min_capable_len
                and aln.ts <= ctrl_r - anchor
                and aln.te >= ctrl_r + anchor
                and aln.ts >= spec.local_a - tol
            )
            if not (near_junction or on_ctrl_l or on_ctrl_r):
                return False
        elif spec.alt_left_id and aln.target_id == spec.alt_left_id:
            shift = bracket_bp + 2 * tol
            direct_span = (
                aln.ts <= spec.local_alt_left - anchor
                and aln.te >= spec.local_alt_left + anchor
            )
            shifted_ok = (
                (pair_shifted_ok or aln.qlen >= min_capable_len)
                and aln.ts < spec.local_alt_left + shift
                and aln.te > spec.local_alt_left - shift
                and (aln.te - aln.ts) >= 2 * anchor
            )
            if not (direct_span or shifted_ok):
                return False
        elif spec.alt_right_id and aln.target_id == spec.alt_right_id:
            shift = bracket_bp + 2 * tol
            direct_span = (
                aln.ts <= spec.local_alt_right - anchor
                and aln.te >= spec.local_alt_right + anchor
            )
            shifted_ok = (
                (pair_shifted_ok or aln.qlen >= min_capable_len)
                and aln.ts < spec.local_alt_right + shift
                and aln.te > spec.local_alt_right - shift
                and (aln.te - aln.ts) >= 2 * anchor
            )
            if not (direct_span or shifted_ok):
                return False
    # Relax synthetic-edge clipping for ONT control targets only. In particular,
    # do not admit new alt competitors that could suppress a credible span.
    slack = cfg.edge_slack_bp
    if is_ont and spec and aln.target_id in (spec.junc_id, spec.ctrl_left_id, spec.ctrl_right_id):
        slack = cfg.ont_edge_slack_bp
    if _clip_ok(aln, cfg.max_span_clip_fraction, slack):
        return True
    if spec is None:
        return False
    # Allow one-sided clipping ONLY when the clipped end terminates at a candidate breakpoint!
    lclip, rclip = _unexplained_clips(aln, slack)
    budget = max(slack, int(round(cfg.max_span_clip_fraction * aln.qlen)))
    tol = cfg.breakpoint_clip_tol_bp
    if aln.target_id == spec.junc_id:
        near_left_end = (spec.local_a - tol) <= aln.ts <= (spec.local_b + tol)
        near_right_end = (spec.local_a - tol) <= aln.te <= (spec.local_b + tol)
        if (lclip <= budget and near_right_end) or (rclip <= budget and near_left_end):
            return True
    elif spec.alt_left_id and aln.target_id == spec.alt_left_id:
        near_alt = abs(aln.ts - spec.local_alt_left) <= tol or abs(aln.te - spec.local_alt_left) <= tol
        if near_alt and min(lclip, rclip) <= budget:
            return True
    elif spec.alt_right_id and aln.target_id == spec.alt_right_id:
        near_alt = abs(aln.ts - spec.local_alt_right) <= tol or abs(aln.te - spec.local_alt_right) <= tol
        if near_alt and min(lclip, rclip) <= budget:
            return True
    return False


def parse_assay_paf(
    paf_path: Path,
    valid_targets: set[str],
    *,
    library_idx: int = 0,
    max_hits_per_candidate: int | None = None,
    specs_by_target: Mapping[str, TargetSpec] | None = None,
    min_al: int = 0,
    min_identity: float = 0.0,
    assay_config: AssayConfig | None = None,
    is_ont: bool = False,
) -> tuple[list[ReadAlignment], dict[int, int]]:
    """Parse PAF rows while filtering off-locus TE fragments and bounding per-candidate memory."""
    cfg = assay_config or AssayConfig()
    rows: list[ReadAlignment] = []
    counts_by_cand: dict[int, int] = defaultdict(int)
    apply_filter = min_al > 0 or min_identity > 0.0

    def _flush_read_group(group: list[ReadAlignment]) -> None:
        if not group:
            return
        # Determine per-candidate whether this read has a valid shifted-span alt winner
        # (best_junc_nm >= anchor AND alt.nm >= best_junc_nm + min_alt_advantage_bp).
        # Consecutive read-grouped evaluation is O(1) RAM and 100% lossless for
        # shifted_span while dropping off-locus LTR reads hitting shared flank copies.
        shifted_winner_cands: set[int] = set()
        if apply_filter and specs_by_target:
            junc_nm_by_cand: dict[int, int] = {}
            alt_hits_by_cand: dict[int, list[tuple[ReadAlignment, TargetSpec]]] = defaultdict(list)
            for h in group:
                if h.al < min_al or h.identity < min_identity:
                    continue
                spec = specs_by_target.get(h.target_id)
                if spec is None:
                    continue
                cidx = spec.candidate_index
                if h.target_id == spec.junc_id:
                    if h.nm > junc_nm_by_cand.get(cidx, 0):
                        junc_nm_by_cand[cidx] = h.nm
                elif (spec.alt_left_id and h.target_id == spec.alt_left_id) or (
                    spec.alt_right_id and h.target_id == spec.alt_right_id
                ):
                    alt_hits_by_cand[cidx].append((h, spec))
            for cidx, jnm in junc_nm_by_cand.items():
                if jnm < cfg.min_anchor_bp:
                    continue
                for ah, spec in alt_hits_by_cand.get(cidx, ()):
                    if ah.nm < jnm + cfg.min_alt_advantage_bp:
                        continue
                    shift = (spec.local_b - spec.local_a) + 2 * cfg.breakpoint_clip_tol_bp
                    local_alt = (
                        spec.local_alt_left
                        if (spec.alt_left_id and ah.target_id == spec.alt_left_id)
                        else spec.local_alt_right
                    )
                    if (
                        ah.ts < local_alt + shift
                        and ah.te > local_alt - shift
                        and (ah.te - ah.ts) >= 2 * cfg.min_anchor_bp
                    ):
                        shifted_winner_cands.add(cidx)
                        break

        for aln in group:
            target_id = aln.target_id
            cand_prefix = target_id.split("__", 1)[0]
            cand_idx = int(cand_prefix[4:]) if cand_prefix.startswith("cand") and cand_prefix[4:].isdigit() else -1
            if apply_filter:
                spec = specs_by_target.get(target_id) if specs_by_target else None
                cidx_key = spec.candidate_index if spec is not None else cand_idx
                if not _is_locus_relevant_hit(
                    aln,
                    spec,
                    min_al=min_al,
                    min_identity=min_identity,
                    cfg=cfg,
                    is_ont=is_ont,
                    pair_shifted_ok=(cidx_key in shifted_winner_cands),
                ):
                    continue
            counts_by_cand[cand_idx] += 1
            if max_hits_per_candidate is not None and counts_by_cand[cand_idx] > max_hits_per_candidate:
                continue
            rows.append(aln)

    cur_read_id: str | None = None
    cur_group: list[ReadAlignment] = []
    with paf_path.open("r", encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            parts = line.split("\t", 12)
            if len(parts) < 12:
                continue
            target_id = parts[5]
            if target_id not in valid_targets:
                continue
            aln = ReadAlignment(
                read_id=parts[0],
                qlen=int(parts[1]),
                qs=int(parts[2]),
                qe=int(parts[3]),
                strand=parts[4],
                target_id=target_id,
                tlen=int(parts[6]),
                ts=int(parts[7]),
                te=int(parts[8]),
                nm=int(parts[9]),
                al=int(parts[10]),
                mq=int(parts[11]),
                library_idx=library_idx,
            )
            if cur_read_id is not None and aln.read_id != cur_read_id:
                _flush_read_group(cur_group)
                cur_group = []
            cur_read_id = aln.read_id
            cur_group.append(aln)
    _flush_read_group(cur_group)
    return rows, dict(counts_by_cand)


def score_junction_alignments(
    spec: TargetSpec,
    alignments: Sequence[ReadAlignment],
    *,
    library_hashes: Sequence[str],
    library_presets: Sequence[str],
    assay_config: AssayConfig | None = None,
    total_hits_override: int | None = None,
) -> AssayMetrics:
    """Deterministically score read alignments for one candidate junction."""
    cfg = assay_config or AssayConfig()

    if spec.pre_breaker_reason is not None:
        evidence_payload = {
            "spec": asdict(spec),
            "libraries": list(library_hashes),
            "presets": list(library_presets),
            "repeat_breaker_reason": spec.pre_breaker_reason,
            "counts": {
                "credible_spans": 0,
                "left_controls": 0,
                "right_controls": 0,
                "left_alternative": 0,
                "right_alternative": 0,
                "powered": False,
            },
        }
        return AssayMetrics(
            libraries=tuple(library_hashes),
            evidence_sha256=sha256_bytes(canonical_json(evidence_payload).encode("utf-8")),
            powered=False,
            credible_spans=0,
            left_controls=0,
            right_controls=0,
            left_alternative=0,
            right_alternative=0,
            alt_left_source=spec.alt_left_source,
            alt_right_source=spec.alt_right_source,
            repeat_breaker_reason=spec.pre_breaker_reason,
            left_shoulder_complexity=spec.left_shoulder_complexity,
            right_shoulder_complexity=spec.right_shoulder_complexity,
            cross_shoulder_overlap=spec.cross_shoulder_overlap,
            total_candidate_hits=0,
            diagnostics=dict(
                libraries=list(library_hashes),
                presets=list(library_presets),
                platform=(
                    "ont"
                    if library_presets and all(p == "map-ont" for p in library_presets)
                    else ("hybrid" if len(set(library_presets)) > 1 else (library_presets[0] if library_presets else "unknown"))
                ),
                inactive=True,
                breaker=spec.pre_breaker_reason,
                breaker_precedence=["pre_breaker", "max_candidate_hits", "excessive_control_depth"],
                alt_loci={
                    "left": (
                        dict(dataset=spec.alt_left_source[0], contig=spec.alt_left_source[1], pos=spec.alt_left_source[2], mode="inactive")
                        if spec.alt_left_source
                        else dict(mode="inactive")
                    ),
                    "right": (
                        dict(dataset=spec.alt_right_source[0], contig=spec.alt_right_source[1], pos=spec.alt_right_source[2], mode="inactive")
                        if spec.alt_right_source
                        else dict(mode="inactive")
                    ),
                },
            ),
        )

    anchor = cfg.min_anchor_bp
    span_anchor = min(anchor, cfg.min_span_anchor_bp)
    bracket_bp = spec.local_b - spec.local_a
    min_capable_len = bracket_bp + 2 * anchor

    ctrl_L, ctrl_R = _proximal_control_points(spec, cfg)

    altL_spans = bool(
        spec.alt_left_id
        and spec.local_alt_left >= anchor
        and (spec.alt_left_len - spec.local_alt_left) >= anchor
    )
    altR_spans = bool(
        spec.alt_right_id
        and spec.local_alt_right >= anchor
        and (spec.alt_right_len - spec.local_alt_right) >= anchor
    )
    ctrlL_out_ok = bool(
        spec.ctrl_left_id
        and spec.local_ctrl_left >= anchor
        and (spec.ctrl_left_len - spec.local_ctrl_left) >= anchor
    )
    ctrlR_out_ok = bool(
        spec.ctrl_right_id
        and spec.local_ctrl_right >= anchor
        and (spec.ctrl_right_len - spec.local_ctrl_right) >= anchor
    )

    by_read: dict[tuple[int, str], list[ReadAlignment]] = defaultdict(list)
    relevant_targets = {spec.junc_id}
    if spec.alt_left_id:
        relevant_targets.add(spec.alt_left_id)
    if spec.alt_right_id:
        relevant_targets.add(spec.alt_right_id)
    if spec.ctrl_left_id:
        relevant_targets.add(spec.ctrl_left_id)
    if spec.ctrl_right_id:
        relevant_targets.add(spec.ctrl_right_id)

    relevant_count = 0
    for aln in alignments:
        if aln.target_id in relevant_targets:
            relevant_count += 1
            by_read[(aln.library_idx, aln.read_id)].append(aln)

    total_hits = total_hits_override if total_hits_override is not None else relevant_count
    breaker_reason: str | None = None
    if total_hits > cfg.max_candidate_hits:
        breaker_reason = "excessive_hit_saturation"

    credible_spans = 0
    ambiguous = 0
    alt_counts = {side: dict(direct=0, shifted=0, clip=0) for side in ("left", "right")}
    proximal_left_controls = 0
    proximal_right_controls = 0
    outward_left_controls = 0
    outward_right_controls = 0
    left_alternative = 0
    right_alternative = 0
    evidence_rows: list[tuple] = []

    for (lib_idx, read_id), group in sorted(by_read.items()):
        preset = library_presets[lib_idx] if lib_idx < len(library_presets) else "map-hifi"
        is_ont = preset == "map-ont"
        min_id = cfg.ont_min_identity if is_ont else cfg.hifi_min_identity
        min_span_id = cfg.ont_min_span_identity if is_ont else cfg.hifi_min_span_identity
        comp_min_id = min(min_id, min_span_id)
        span_max_clip = cfg.max_span_clip_fraction if is_ont else cfg.hifi_max_span_clip_fraction

        junc_hits = [h for h in group if h.target_id == spec.junc_id]
        altL_hits = [h for h in group if spec.alt_left_id and h.target_id == spec.alt_left_id]
        altR_hits = [h for h in group if spec.alt_right_id and h.target_id == spec.alt_right_id]
        ctrlL_hits = [h for h in group if spec.ctrl_left_id and h.target_id == spec.ctrl_left_id]
        ctrlR_hits = [h for h in group if spec.ctrl_right_id and h.target_id == spec.ctrl_right_id]

        best_junc_nm = max((h.nm for h in junc_hits if h.identity >= comp_min_id), default=0)
        best_altL_nm = max((h.nm for h in altL_hits if h.identity >= comp_min_id), default=0)
        best_altR_nm = max((h.nm for h in altR_hits if h.identity >= comp_min_id), default=0)
        best_alt_nm = max(best_altL_nm, best_altR_nm)

        is_span = False
        for h in junc_hits:
            req_span_anchor = (
                max(span_anchor, cfg.hifi_min_span_anchor_bp)
                if (not is_ont and h.qlen >= cfg.hifi_long_read_min_bp)
                else span_anchor
            )
            if (
                h.identity >= min_span_id
                and h.ts <= spec.local_a - req_span_anchor
                and h.te >= spec.local_b + req_span_anchor
                and _clip_ok(h, span_max_clip, cfg.edge_slack_bp)
                and h.nm >= best_alt_nm - cfg.min_alt_advantage_bp
            ):
                is_span = True
                break
        if is_span:
            credible_spans += 1
            ambiguous += int(h.mq < 20 or h.mq == 255 or h.nm < best_alt_nm + cfg.min_alt_advantage_bp)

        qlen = group[0].qlen
        control_slack = cfg.ont_edge_slack_bp if is_ont else cfg.edge_slack_bp
        control_max_clip = max(cfg.max_clip_fraction, span_max_clip)
        control_clip_budget = max(control_slack, int(round(control_max_clip * qlen)))
        if ctrl_L is not None and qlen >= min_capable_len:
            for h in junc_hits:
                if (
                    h.identity >= min_id
                    and h.ts <= ctrl_L - anchor
                    and h.te >= ctrl_L + anchor
                    and h.te <= spec.local_b + cfg.breakpoint_clip_tol_bp
                ):
                    lclip, rclip = _unexplained_clips(h, control_slack)
                    near_break = (spec.local_a - cfg.breakpoint_clip_tol_bp) <= h.te <= (
                        spec.local_b + cfg.breakpoint_clip_tol_bp
                    )
                    if lclip <= control_clip_budget and (near_break or rclip <= control_clip_budget):
                        proximal_left_controls += 1
                        break

        if ctrl_R is not None and qlen >= min_capable_len:
            for h in junc_hits:
                if (
                    h.identity >= min_id
                    and h.ts <= ctrl_R - anchor
                    and h.te >= ctrl_R + anchor
                    and h.ts >= spec.local_a - cfg.breakpoint_clip_tol_bp
                ):
                    lclip, rclip = _unexplained_clips(h, control_slack)
                    near_break = (spec.local_a - cfg.breakpoint_clip_tol_bp) <= h.ts <= (
                        spec.local_b + cfg.breakpoint_clip_tol_bp
                    )
                    if rclip <= control_clip_budget and (near_break or lclip <= control_clip_budget):
                        proximal_right_controls += 1
                        break

        if ctrlL_out_ok and qlen >= min_capable_len:
            for h in ctrlL_hits:
                if (
                    h.identity >= min_id
                    and h.ts <= spec.local_ctrl_left - anchor
                    and h.te >= spec.local_ctrl_left + anchor
                    and _clip_ok(h, control_max_clip, control_slack)
                ):
                    outward_left_controls += 1
                    break

        if ctrlR_out_ok and qlen >= min_capable_len:
            for h in ctrlR_hits:
                if (
                    h.identity >= min_id
                    and h.ts <= spec.local_ctrl_right - anchor
                    and h.te >= spec.local_ctrl_right + anchor
                    and _clip_ok(h, control_max_clip, control_slack)
                ):
                    outward_right_controls += 1
                    break

        if not is_span:
            clip_budget = max(cfg.edge_slack_bp, int(round(cfg.max_clip_fraction * qlen)))
            shift = bracket_bp + 2 * cfg.breakpoint_clip_tol_bp
            if altL_spans:
                for h in altL_hits:
                    if (
                        h.identity >= min_id
                        and _clip_ok(h, cfg.max_clip_fraction, cfg.edge_slack_bp)
                        and h.nm >= best_junc_nm + cfg.min_alt_advantage_bp
                    ):
                        direct_span = (
                            h.ts <= spec.local_alt_left - anchor
                            and h.te >= spec.local_alt_left + anchor
                        )
                        shifted_span = (
                            best_junc_nm >= anchor
                            and h.ts < spec.local_alt_left + shift
                            and h.te > spec.local_alt_left - shift
                            and (h.te - h.ts) >= 2 * anchor
                        )
                        if direct_span or shifted_span:
                            alt_counts["left"]["direct" if direct_span else "shifted"] += 1
                            left_alternative += 1
                            break
            else:
                # Fallback when no spanning opposing witness exists (terminal witness or
                # read-evidence-only junction without opposing assemblies): count reads
                # cleanly anchored on the left flank and clipped right at the junction.
                for h in junc_hits:
                    if (
                        h.identity >= min_id
                        and h.ts <= spec.local_a - anchor
                        and (spec.local_a - cfg.breakpoint_clip_tol_bp) <= h.te <= (spec.local_b + cfg.breakpoint_clip_tol_bp)
                    ):
                        lclip, rclip = _unexplained_clips(h, cfg.edge_slack_bp)
                        if lclip <= clip_budget and rclip >= anchor:
                            alt_counts["left"]["clip"] += 1
                            left_alternative += 1
                            break

            if altR_spans:
                for h in altR_hits:
                    if (
                        h.identity >= min_id
                        and _clip_ok(h, cfg.max_clip_fraction, cfg.edge_slack_bp)
                        and h.nm >= best_junc_nm + cfg.min_alt_advantage_bp
                    ):
                        direct_span = (
                            h.ts <= spec.local_alt_right - anchor
                            and h.te >= spec.local_alt_right + anchor
                        )
                        shifted_span = (
                            best_junc_nm >= anchor
                            and h.ts < spec.local_alt_right + shift
                            and h.te > spec.local_alt_right - shift
                            and (h.te - h.ts) >= 2 * anchor
                        )
                        if direct_span or shifted_span:
                            alt_counts["right"]["direct" if direct_span else "shifted"] += 1
                            right_alternative += 1
                            break
            else:
                # Fallback when no spanning opposing witness exists (terminal witness or
                # read-evidence-only junction without opposing assemblies): count reads
                # cleanly anchored on the right flank and clipped right at the junction.
                for h in junc_hits:
                    if (
                        h.identity >= min_id
                        and h.te >= spec.local_b + anchor
                        and (spec.local_a - cfg.breakpoint_clip_tol_bp) <= h.ts <= (spec.local_b + cfg.breakpoint_clip_tol_bp)
                    ):
                        lclip, rclip = _unexplained_clips(h, cfg.edge_slack_bp)
                        if rclip <= clip_budget and lclip >= anchor:
                            alt_counts["right"]["clip"] += 1
                            right_alternative += 1
                            break

        if breaker_reason is None:
            for h in sorted(
                group,
                key=lambda x: (x.target_id, x.ts, x.te, x.qs, x.qe, x.strand, x.nm, x.al, x.mq),
            ):
                evidence_rows.append(
                    (
                        lib_idx,
                        read_id,
                        h.target_id,
                        h.qlen,
                        h.qs,
                        h.qe,
                        h.strand,
                        h.tlen,
                        h.ts,
                        h.te,
                        h.nm,
                        h.al,
                        h.mq,
                    )
                )

    left_controls = (
        max(proximal_left_controls, outward_left_controls)
        if ctrlL_out_ok
        else proximal_left_controls
    )
    right_controls = (
        max(proximal_right_controls, outward_right_controls)
        if ctrlR_out_ok
        else proximal_right_controls
    )

    if breaker_reason is None and max(left_controls, right_controls) > cfg.max_control_depth:
        breaker_reason = "excessive_control_depth"

    has_ont_lib = any(p == "map-ont" for p in library_presets)
    ultra_wide_ont_powered = (
        has_ont_lib
        and bracket_bp > ULTRA_WIDE_BRACKET_BP
        and credible_spans == 0
        and min(left_controls, right_controls) >= ULTRA_WIDE_MIN_CONTROLS_EACH
        and (left_controls + right_controls) >= ULTRA_WIDE_MIN_CONTROLS_TOTAL
        and min(left_alternative, right_alternative) >= ULTRA_WIDE_MIN_ALT_EACH
    )
    powered = (
        breaker_reason is None
        and (ctrl_L is not None or ctrlL_out_ok)
        and (ctrl_R is not None or ctrlR_out_ok)
        and (
            min(left_controls, right_controls) >= cfg.min_controls_powered
            or ultra_wide_ont_powered
        )
    )
    evidence_payload = {
        "spec": asdict(spec),
        "libraries": list(library_hashes),
        "presets": list(library_presets),
        "repeat_breaker_reason": breaker_reason,
        "total_candidate_hits": total_hits,
        "counts": {
            "credible_spans": credible_spans,
            "left_controls": left_controls,
            "right_controls": right_controls,
            "left_alternative": left_alternative,
            "right_alternative": right_alternative,
            "powered": powered,
        },
        "alignments": evidence_rows if breaker_reason is None else [],
    }
    evidence_sha256 = sha256_bytes(canonical_json(evidence_payload).encode("utf-8"))
    return AssayMetrics(
        libraries=tuple(library_hashes),
        evidence_sha256=evidence_sha256,
        powered=powered,
        credible_spans=credible_spans,
        left_controls=left_controls,
        right_controls=right_controls,
        left_alternative=left_alternative,
        right_alternative=right_alternative,
        alt_left_source=spec.alt_left_source,
        alt_right_source=spec.alt_right_source,
        repeat_breaker_reason=breaker_reason,
        left_shoulder_complexity=spec.left_shoulder_complexity,
        right_shoulder_complexity=spec.right_shoulder_complexity,
        cross_shoulder_overlap=spec.cross_shoulder_overlap,
        total_candidate_hits=total_hits,
        outward_control_rescued=spec.outward_control_rescued,
        diagnostics=dict(
            libraries=list(library_hashes),
            presets=list(library_presets),
            platform=(
                "ont"
                if library_presets and all(p == "map-ont" for p in library_presets)
                else ("hybrid" if len(set(library_presets)) > 1 else (library_presets[0] if library_presets else "unknown"))
            ),
            alternatives=alt_counts,
            alt_loci={
                "left": (
                    dict(dataset=spec.alt_left_source[0], contig=spec.alt_left_source[1], pos=spec.alt_left_source[2], mode="span" if altL_spans else "clip")
                    if spec.alt_left_source
                    else dict(mode="clip")
                ),
                "right": (
                    dict(dataset=spec.alt_right_source[0], contig=spec.alt_right_source[1], pos=spec.alt_right_source[2], mode="span" if altR_spans else "clip")
                    if spec.alt_right_source
                    else dict(mode="clip")
                ),
            },
            hit_cap=cfg.max_candidate_hits,
            depth_cap=cfg.max_control_depth,
            truncated=total_hits > relevant_count,
            saturated=total_hits > cfg.max_candidate_hits,
            breaker="max_candidate_hits" if total_hits > cfg.max_candidate_hits else breaker_reason,
            breaker_precedence=["max_candidate_hits", "excessive_control_depth"],
            depth_exceeded=max(left_controls, right_controls) > cfg.max_control_depth,
            ambiguous_spans=ambiguous,
            discriminating_spans=credible_spans - ambiguous,
            controls={
                side: dict(
                    proximal=count,
                    proximal_site=None if site is None else spec.source_start + site,
                    outward=out,
                    outward_site=center,
                )
                for side, count, site, out, center in (
                    ("left", proximal_left_controls, ctrl_L, outward_left_controls, spec.outward_left),
                    ("right", proximal_right_controls, ctrl_R, outward_right_controls, spec.outward_right),
                )
            },
        ),
    )


def _merge_hifi_and_ont_metrics(
    hifi: AssayMetrics,
    ont: AssayMetrics,
    *,
    bracket_bp: int,
    cfg: AssayConfig,
) -> AssayMetrics:
    """Combine HiFi alternative/span evidence with ONT span/control evidence."""
    if hifi.repeat_breaker_reason is not None or ont.repeat_breaker_reason is not None:
        return ont
    credible_spans = hifi.credible_spans + ont.credible_spans
    left_controls = max(hifi.left_controls, ont.left_controls)
    right_controls = max(hifi.right_controls, ont.right_controls)
    left_alternative = max(hifi.left_alternative, ont.left_alternative)
    right_alternative = max(hifi.right_alternative, ont.right_alternative)
    breaker_reason: str | None = None
    if max(left_controls, right_controls) > cfg.max_control_depth:
        breaker_reason = "excessive_control_depth"
    ultra_wide_ont_powered = (
        bracket_bp > ULTRA_WIDE_BRACKET_BP
        and credible_spans == 0
        and min(left_controls, right_controls) >= ULTRA_WIDE_MIN_CONTROLS_EACH
        and (left_controls + right_controls) >= ULTRA_WIDE_MIN_CONTROLS_TOTAL
        and min(left_alternative, right_alternative) >= ULTRA_WIDE_MIN_ALT_EACH
    )
    powered = (
        breaker_reason is None
        and (
            min(left_controls, right_controls) >= cfg.min_controls_powered
            or ultra_wide_ont_powered
        )
    )
    merged_libs = tuple(dict.fromkeys((*hifi.libraries, *ont.libraries)))
    merged_payload = {
        "schema": "cgat.q0_chimera_assay_merged_hifi_ont.v1",
        "hifi_evidence_sha256": hifi.evidence_sha256,
        "ont_evidence_sha256": ont.evidence_sha256,
        "libraries": list(merged_libs),
        "repeat_breaker_reason": breaker_reason,
        "counts": {
            "credible_spans": credible_spans,
            "left_controls": left_controls,
            "right_controls": right_controls,
            "left_alternative": left_alternative,
            "right_alternative": right_alternative,
            "powered": powered,
        },
    }
    return AssayMetrics(
        libraries=merged_libs,
        evidence_sha256=sha256_bytes(canonical_json(merged_payload).encode("utf-8")),
        powered=powered,
        credible_spans=credible_spans,
        left_controls=left_controls,
        right_controls=right_controls,
        left_alternative=left_alternative,
        right_alternative=right_alternative,
        alt_left_source=ont.alt_left_source or hifi.alt_left_source,
        alt_right_source=ont.alt_right_source or hifi.alt_right_source,
        repeat_breaker_reason=breaker_reason,
        left_shoulder_complexity=ont.left_shoulder_complexity,
        right_shoulder_complexity=ont.right_shoulder_complexity,
        cross_shoulder_overlap=ont.cross_shoulder_overlap,
        total_candidate_hits=hifi.total_candidate_hits + ont.total_candidate_hits,
        outward_control_rescued=ont.outward_control_rescued or hifi.outward_control_rescued,
        diagnostics=dict(hifi=hifi.diagnostics, ont=ont.diagnostics),
    )


def _tail_text(path: Path, max_bytes: int = 1024) -> str:
    try:
        data = path.read_bytes()
        return data[-max_bytes:].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def is_bgzf_header(header: bytes) -> bool:
    """Return True iff ``header`` starts with an RFC 1952 BGZF gzip member (FEXTRA + 'BC')."""
    if len(header) < 18:
        return False
    if header[0:2] != b"\x1f\x8b" or header[2] != 8:
        return False
    flags = header[3]
    if not (flags & 0x04):
        return False
    xlen = int.from_bytes(header[10:12], "little")
    end = min(len(header), 12 + xlen)
    pos = 12
    while pos + 4 <= end:
        si1, si2 = header[pos], header[pos + 1]
        slen = int.from_bytes(header[pos + 2 : pos + 4], "little")
        if si1 == 66 and si2 == 67 and slen == 2 and pos + 4 + slen <= end:
            return True
        pos += 4 + slen
    return False


def choose_minimap2_batch_size(memory_gb: float | None) -> str:
    """Scale minimap2 ``-K`` safely by per-worker memory budget (capped at 2G)."""
    if memory_gb is None or memory_gb < 16:
        return "500M"
    if memory_gb < 48:
        return "1G"
    return "2G"


def plan_decompressor_and_threads(
    read_path: Path,
    first_chunk: bytes,
    threads: int,
    *,
    samtools_bin: str = "samtools",
) -> tuple[str, list[str] | None, bool, int]:
    """Select the fastest available decompressor and split threads without oversubscription.

    Returns ``(mode_name, stage_cmd, uses_file_path, mm2_threads)``.
    """
    total = max(1, int(threads))
    decomp_threads = max(1, min(max(2, total // 3), 16))
    if total > 1:
        decomp_threads = min(decomp_threads, total - 1)
    else:
        decomp_threads = 1

    suffix = read_path.suffix.lower()
    if suffix in {".bam", ".cram"}:
        samtools = shutil.which(samtools_bin) if "/" not in samtools_bin else samtools_bin
        if not samtools or not _is_executable_file(Path(samtools)):
            raise Q0EvidenceError(f"samtools executable not found for BAM/CRAM input: {samtools_bin}")
        mm2_threads = max(1, total - decomp_threads)
        return (
            "samtools",
            [samtools, "fasta", "-@", str(decomp_threads), "-"],
            False,
            mm2_threads,
        )

    if is_bgzf_header(first_chunk):
        bgzip = shutil.which("bgzip")
        if bgzip:
            mm2_threads = max(1, total - decomp_threads)
            return (
                "bgzip",
                [bgzip, "-dc", "-@", str(decomp_threads), str(read_path)],
                True,
                mm2_threads,
            )
        rapidgzip = shutil.which("rapidgzip")
        if rapidgzip:
            mm2_threads = max(1, total - decomp_threads)
            return (
                "rapidgzip",
                [rapidgzip, "-d", "-c", "-P", str(decomp_threads), str(read_path)],
                True,
                mm2_threads,
            )
        igzip = shutil.which("igzip")
        if igzip:
            return ("igzip", [igzip, "-dc"], False, max(1, total - 1))
        pigz = shutil.which("pigz")
        if pigz:
            return ("pigz", [pigz, "-dc"], False, max(1, total - 1))
        gzip_bin = shutil.which("gzip")
        if gzip_bin:
            return ("gzip", [gzip_bin, "-dc"], False, max(1, total - 1))
        return ("zlib", None, False, max(1, total - 1))

    if first_chunk[:2] == b"\x1f\x8b":
        rapidgzip = shutil.which("rapidgzip")
        if rapidgzip:
            mm2_threads = max(1, total - decomp_threads)
            return (
                "rapidgzip",
                [rapidgzip, "-d", "-c", "-P", str(decomp_threads), str(read_path)],
                True,
                mm2_threads,
            )
        igzip = shutil.which("igzip")
        if igzip:
            return ("igzip", [igzip, "-dc"], False, max(1, total - 1))
        pigz = shutil.which("pigz")
        if pigz:
            return ("pigz", [pigz, "-dc"], False, max(1, total - 1))
        gzip_bin = shutil.which("gzip")
        if gzip_bin:
            return ("gzip", [gzip_bin, "-dc"], False, max(1, total - 1))
        return ("zlib", None, False, max(1, total - 1))

    return ("raw", None, False, total)


def _put_with_abort(
    target_queue: queue.Queue[bytes | None],
    item: bytes,
    abort_event: threading.Event,
) -> bool:
    while not abort_event.is_set():
        try:
            target_queue.put(item, timeout=0.05)
            return True
        except queue.Full:
            continue
    return False


def _send_sentinel(
    target_queue: queue.Queue[bytes | None],
    abort_event: threading.Event,
) -> None:
    """Enqueue EOF sentinel without EVER dropping data chunks during normal backpressure."""
    while True:
        try:
            target_queue.put(None, timeout=0.05)
            return
        except queue.Full:
            if abort_event.is_set():
                try:
                    target_queue.get_nowait()
                except queue.Empty:
                    pass


def _resolve_seqkit(minimap2_bin: str) -> str | None:
    """Resolve ``seqkit`` from minimap2's sibling bin directory first, then ``PATH``."""
    try:
        sibling = Path(minimap2_bin).resolve().parent / "seqkit"
        if _is_executable_file(sibling):
            return str(sibling)
    except OSError:
        pass
    found = shutil.which("seqkit")
    return str(Path(found).resolve()) if found else None


class _FastxLengthFilter:
    """Incremental streaming FASTA/FASTQ length filter (fallback when ``seqkit`` is absent)."""

    def __init__(self, min_len: int) -> None:
        self.min_len = max(0, int(min_len))
        self._mode: str | None = None  # "fastq" | "fasta"
        self._partial = b""
        self._fq_buf: list[bytes] = []
        self._fa_header: bytes | None = None
        self._fa_lines: list[bytes] = []
        self._fa_len = 0

    def _process_line(self, line: bytes, out: list[bytes]) -> None:
        if self._mode is None:
            stripped = line.lstrip()
            if not stripped:
                return
            if stripped.startswith(b"@"):
                self._mode = "fastq"
            elif stripped.startswith(b">"):
                self._mode = "fasta"
            else:
                out.append(line)
                return

        if self._mode == "fastq":
            self._fq_buf.append(line)
            if len(self._fq_buf) == 4:
                seq_line = self._fq_buf[1]
                if len(seq_line.rstrip(b"\r\n")) >= self.min_len:
                    out.extend(self._fq_buf)
                self._fq_buf.clear()
            return

        # FASTA mode (supports single- and multi-line records)
        if line.startswith(b">"):
            if self._fa_header is not None and self._fa_len >= self.min_len:
                out.append(self._fa_header)
                out.extend(self._fa_lines)
            self._fa_header = line
            self._fa_lines = []
            self._fa_len = 0
        elif self._fa_header is not None:
            self._fa_lines.append(line)
            self._fa_len += len(line.rstrip(b"\r\n"))

    def feed(self, chunk: bytes) -> bytes:
        if self.min_len <= 0 or not chunk:
            return chunk
        data = self._partial + chunk
        lines = data.splitlines(keepends=True)
        if lines and not lines[-1].endswith(b"\n"):
            self._partial = lines.pop()
        else:
            self._partial = b""
        out: list[bytes] = []
        for line in lines:
            self._process_line(line, out)
        return b"".join(out)

    def flush(self) -> bytes:
        if self.min_len <= 0:
            return b""
        out: list[bytes] = []
        if self._partial:
            self._process_line(self._partial, out)
            self._partial = b""
        if self._mode == "fasta" and self._fa_header is not None:
            if self._fa_len >= self.min_len:
                out.append(self._fa_header)
                out.extend(self._fa_lines)
            self._fa_header = None
            self._fa_lines = []
            self._fa_len = 0
        self._fq_buf.clear()
        return b"".join(out)


def _spawn_tee_consumers(
    cmd_primary: list[str],
    paf_primary,
    err_primary,
    cmd_secondary: list[str],
    paf_secondary,
    err_secondary,
    q_depth: int,
    abort_event: threading.Event,
    tee_errors: list[BaseException],
):
    """Spawn primary & secondary minimap2 consumers fed via bounded queues."""
    p1 = subprocess.Popen(cmd_primary, stdin=subprocess.PIPE, stdout=paf_primary, stderr=err_primary)
    p2 = subprocess.Popen(cmd_secondary, stdin=subprocess.PIPE, stdout=paf_secondary, stderr=err_secondary)
    assert p1.stdin is not None and p2.stdin is not None
    q1: queue.Queue[bytes | None] = queue.Queue(maxsize=q_depth)
    q2: queue.Queue[bytes | None] = queue.Queue(maxsize=q_depth)

    def _sink_writer(q: queue.Queue[bytes | None], pipe) -> None:
        broken = False
        try:
            while True:
                item = q.get()
                if item is None:
                    break
                if broken:
                    continue
                try:
                    pipe.write(item)
                except BrokenPipeError:
                    broken = True
        except BaseException as exc:
            tee_errors.append(exc)
            abort_event.set()
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    t1 = threading.Thread(target=_sink_writer, args=(q1, p1.stdin), name="chimera-tee-primary", daemon=True)
    t2 = threading.Thread(target=_sink_writer, args=(q2, p2.stdin), name="chimera-tee-seam", daemon=True)
    t1.start()
    t2.start()

    class _TeeSink:
        def write(self, data: bytes) -> None:
            if not data:
                return
            _put_with_abort(q1, data, abort_event)
            _put_with_abort(q2, data, abort_event)

        def close(self) -> None:
            _send_sentinel(q1, abort_event)
            _send_sentinel(q2, abort_event)
            t1.join()
            t2.join()

    return p1, p2, _TeeSink(), (t1, t2)


def stream_hash_and_align_library(
    read_path: Path,
    target_fasta: Path,
    out_paf: Path,
    *,
    preset: str,
    threads: int,
    memory_gb: float | None = None,
    minimap2_bin: str = "minimap2",
    samtools_bin: str = "samtools",
    chunk_bytes: int = 16 << 20,
    queue_chunks: int = 4,
    min_chain_score: int = 400,
    min_dp_score: int = 600,
    min_read_len: int = 0,
    kmer_size: int | None = None,
    window_size: int | None = None,
    max_secondary: int = 5,
    secondary_target_fasta: Path | None = None,
    secondary_out_paf: Path | None = None,
    secondary_min_chain_score: int = 800,
    secondary_min_dp_score: int = 800,
    secondary_max_secondary: int = 5,
    secondary_kmer_size: int | None = None,
    secondary_window_size: int | None = None,
) -> str:
    """Stream ``read_path`` with decoupled async SHA-256 + multi-core decompression into minimap2.

    When ``secondary_target_fasta`` and ``secondary_out_paf`` are provided, tees the same
    decompressed read stream through bounded queues into a second independent minimap2
    process targeting the compact seam panel (budgeting threads & memory across both
    workers without polluting the primary breakpoint index or re-scanning the library).

    Uses ``-c`` for exact base-level identity (``nm / al``), ``-m`` / ``-s`` to reject
    short dispersed SINE/LINE repeat seeds before DP alignment, and memory-aware ``-K``
    batch sizing. When ``min_read_len > 0``, filters shorter reads before ``minimap2``
    (via ``seqkit seq -m`` when available, or a streaming Python FASTA/FASTQ fallback)
    while still computing the exact SHA-256 of the full raw read file.
    Auto-selects the fastest available decompressor (``bgzip -@`` for BGZF,
    ``rapidgzip -P`` / ``igzip`` / ``pigz`` / ``gzip`` / Python ``zlib`` for gzip,
    ``samtools fasta -@`` for BAM/CRAM, or direct streaming for uncompressed FASTA/FASTQ).
    Returns the lowercase hex SHA-256 digest of ``read_path``.
    """
    mm2 = shutil.which(minimap2_bin) if "/" not in minimap2_bin else minimap2_bin
    if not mm2 or not _is_executable_file(Path(mm2)):
        raise Q0EvidenceError(f"minimap2 executable not found: {minimap2_bin}")

    mm2_err_path = out_paf.with_suffix(".mm2.stderr.log")
    stage_err_path = out_paf.with_suffix(".stage.stderr.log")
    filter_err_path = out_paf.with_suffix(".filter.stderr.log")
    batch_size = choose_minimap2_batch_size(memory_gb)

    with read_path.open("rb") as probe:
        first_chunk = probe.read(chunk_bytes)
        if not first_chunk:
            raise Q0EvidenceError(f"read library is empty: {read_path}")

    mode_name, stage_cmd, uses_file_path, mm2_threads = plan_decompressor_and_threads(
        read_path,
        first_chunk,
        threads,
        samtools_bin=samtools_bin,
    )
    use_python_zlib = mode_name == "zlib"

    min_len = max(0, int(min_read_len))
    filter_cmd: list[str] | None = None
    use_python_filter = False
    if min_len > 0:
        seqkit_bin = _resolve_seqkit(mm2)
        if seqkit_bin is not None:
            filter_threads = min(2, max(1, int(threads) // 8))
            if mm2_threads > filter_threads:
                mm2_threads = max(1, mm2_threads - filter_threads)
            filter_cmd = [seqkit_bin, "seq", "-m", str(min_len), "-j", str(filter_threads)]
        else:
            use_python_filter = True

    has_tee = secondary_target_fasta is not None and secondary_out_paf is not None
    if has_tee:
        seam_threads = max(1, min(2, mm2_threads // 4)) if mm2_threads >= 2 else 1
        primary_mm2_threads = max(1, mm2_threads - seam_threads)
        primary_batch = choose_minimap2_batch_size(memory_gb * 0.75 if memory_gb is not None else None)
        seam_batch = choose_minimap2_batch_size(memory_gb * 0.25 if memory_gb is not None else None)
    else:
        seam_threads = 0
        primary_mm2_threads = mm2_threads
        primary_batch = batch_size
        seam_batch = batch_size

    mm2_cmd = [
        mm2,
        "-x",
        preset,
        "-c",
        *(["-k", str(kmer_size)] if kmer_size is not None else []),
        *(["-w", str(window_size)] if window_size is not None else []),
        "-f",
        "100",
        "-m",
        str(max(40, min_chain_score)),
        "-s",
        str(max(40, min_dp_score)),
        "-K",
        primary_batch,
        "-t",
        str(primary_mm2_threads),
        "--secondary=yes",
        "-N",
        str(max(1, int(max_secondary))),
        "-p",
        "0.5",
        str(target_fasta),
        "-",
    ]
    seam_mm2_cmd = (
        [
            mm2,
            "-x",
            preset,
            "-c",
            *(["-k", str(secondary_kmer_size)] if secondary_kmer_size is not None else []),
            *(["-w", str(secondary_window_size)] if secondary_window_size is not None else []),
            "-f",
            "100",
            "-m",
            str(max(40, secondary_min_chain_score)),
            "-s",
            str(max(40, secondary_min_dp_score)),
            "-K",
            seam_batch,
            "-t",
            str(seam_threads),
            "--secondary=yes",
            "-N",
            str(max(1, int(secondary_max_secondary))),
            "-p",
            "0.5",
            str(secondary_target_fasta),
            "-",
        ]
        if has_tee
        else None
    )

    if has_tee:
        assert secondary_out_paf is not None and seam_mm2_cmd is not None
        seam_err_path = secondary_out_paf.with_suffix(".mm2.stderr.log")
        q_depth = max(2, int(queue_chunks))
        abort_event = threading.Event()
        hash_errors: list[BaseException] = []
        tee_errors: list[BaseException] = []
        hash_result: list[str] = []
        stage_proc: subprocess.Popen[bytes] | None = None
        filter_proc: subprocess.Popen[bytes] | None = None
        mm2_proc: subprocess.Popen[bytes] | None = None
        seam_proc: subprocess.Popen[bytes] | None = None
        stage_rc = filter_rc = mm2_rc = seam_rc = 0
        with (
            out_paf.open("wb") as paf_out,
            mm2_err_path.open("wb") as mm2_err,
            secondary_out_paf.open("wb") as seam_paf_out,
            seam_err_path.open("wb") as seam_err,
            stage_err_path.open("wb") as stage_err,
            filter_err_path.open("wb") as filter_err,
        ):
            try:
                mm2_proc, seam_proc, tee_sink, tee_threads = _spawn_tee_consumers(
                    mm2_cmd,
                    paf_out,
                    mm2_err,
                    seam_mm2_cmd,
                    seam_paf_out,
                    seam_err,
                    q_depth,
                    abort_event,
                    tee_errors,
                )
                if uses_file_path:
                    assert stage_cmd is not None

                    def _tee_file_hash_worker() -> None:
                        h = hashlib.sha256()
                        try:
                            with read_path.open("rb") as hsrc:
                                while True:
                                    block = hsrc.read(chunk_bytes)
                                    if not block:
                                        break
                                    h.update(block)
                            hash_result.append(h.hexdigest())
                        except BaseException as exc:
                            hash_errors.append(exc)
                            abort_event.set()

                    hash_thread = threading.Thread(target=_tee_file_hash_worker, name="chimera-sha256", daemon=True)
                    hash_thread.start()
                    stage_proc = subprocess.Popen(stage_cmd, stdout=subprocess.PIPE, stderr=stage_err)
                    assert stage_proc.stdout is not None
                    src_pipe = stage_proc.stdout
                    if filter_cmd is not None:
                        filter_proc = subprocess.Popen(
                            filter_cmd, stdin=stage_proc.stdout, stdout=subprocess.PIPE, stderr=filter_err
                        )
                        stage_proc.stdout.close()
                        assert filter_proc.stdout is not None
                        src_pipe = filter_proc.stdout
                    flt = _FastxLengthFilter(min_len) if use_python_filter else None
                    try:
                        while not abort_event.is_set():
                            buf = src_pipe.read(chunk_bytes)
                            if not buf:
                                break
                            out_bytes = flt.feed(buf) if flt is not None else buf
                            if out_bytes:
                                tee_sink.write(out_bytes)
                        if flt is not None and not abort_event.is_set():
                            tail = flt.flush()
                            if tail:
                                tee_sink.write(tail)
                    finally:
                        try:
                            src_pipe.close()
                        except OSError:
                            pass
                        tee_sink.close()
                    hash_thread.join()
                    mm2_rc = mm2_proc.wait()
                    seam_rc = seam_proc.wait()
                    filter_rc = filter_proc.wait() if filter_proc is not None else 0
                    stage_rc = stage_proc.wait()
                else:
                    hash_q: queue.Queue[bytes | None] = queue.Queue(maxsize=q_depth)
                    pipe_q: queue.Queue[bytes | None] = queue.Queue(maxsize=q_depth)

                    def _tee_hash_worker() -> None:
                        h = hashlib.sha256()
                        try:
                            while True:
                                item = hash_q.get()
                                if item is None:
                                    break
                                h.update(item)
                            hash_result.append(h.hexdigest())
                        except BaseException as exc:
                            hash_errors.append(exc)
                            abort_event.set()

                    if stage_cmd is not None:
                        stage_proc = subprocess.Popen(
                            stage_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stage_err
                        )
                        assert stage_proc.stdin is not None and stage_proc.stdout is not None
                        stage_sink = stage_proc.stdin
                        out_pipe = stage_proc.stdout
                        if filter_cmd is not None:
                            filter_proc = subprocess.Popen(
                                filter_cmd, stdin=stage_proc.stdout, stdout=subprocess.PIPE, stderr=filter_err
                            )
                            stage_proc.stdout.close()
                            assert filter_proc.stdout is not None
                            out_pipe = filter_proc.stdout

                        def _stage_feed() -> None:
                            broken = False
                            try:
                                while True:
                                    item = pipe_q.get()
                                    if item is None:
                                        break
                                    if broken:
                                        continue
                                    try:
                                        stage_sink.write(item)
                                    except BrokenPipeError:
                                        broken = True
                            except BaseException as exc:
                                tee_errors.append(exc)
                                abort_event.set()
                            finally:
                                try:
                                    stage_sink.close()
                                except OSError:
                                    pass

                        def _stage_drain() -> None:
                            flt = _FastxLengthFilter(min_len) if use_python_filter else None
                            try:
                                while not abort_event.is_set():
                                    buf = out_pipe.read(chunk_bytes)
                                    if not buf:
                                        break
                                    out_bytes = flt.feed(buf) if flt is not None else buf
                                    if out_bytes:
                                        tee_sink.write(out_bytes)
                                if flt is not None and not abort_event.is_set():
                                    tail = flt.flush()
                                    if tail:
                                        tee_sink.write(tail)
                            except BaseException as exc:
                                tee_errors.append(exc)
                                abort_event.set()
                            finally:
                                try:
                                    out_pipe.close()
                                except OSError:
                                    pass
                                tee_sink.close()

                        ht = threading.Thread(target=_tee_hash_worker, name="chimera-sha256", daemon=True)
                        ft = threading.Thread(target=_stage_feed, name="chimera-stage-feed", daemon=True)
                        dt = threading.Thread(target=_stage_drain, name="chimera-stage-drain", daemon=True)
                        ht.start()
                        ft.start()
                        dt.start()
                        try:
                            with read_path.open("rb") as src:
                                while not abort_event.is_set():
                                    chunk = src.read(chunk_bytes)
                                    if not chunk:
                                        break
                                    if not _put_with_abort(hash_q, chunk, abort_event):
                                        break
                                    if not _put_with_abort(pipe_q, chunk, abort_event):
                                        break
                        finally:
                            _send_sentinel(hash_q, abort_event)
                            _send_sentinel(pipe_q, abort_event)
                            ht.join()
                            ft.join()
                            dt.join()
                        mm2_rc = mm2_proc.wait()
                        seam_rc = seam_proc.wait()
                        filter_rc = filter_proc.wait() if filter_proc is not None else 0
                        stage_rc = stage_proc.wait()
                    else:
                        if filter_cmd is not None:
                            filter_proc = subprocess.Popen(
                                filter_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=filter_err
                            )
                            assert filter_proc.stdin is not None and filter_proc.stdout is not None
                            f_in, f_out = filter_proc.stdin, filter_proc.stdout

                            def _f_drain() -> None:
                                try:
                                    while not abort_event.is_set():
                                        buf = f_out.read(chunk_bytes)
                                        if not buf:
                                            break
                                        tee_sink.write(buf)
                                except BaseException as exc:
                                    tee_errors.append(exc)
                                    abort_event.set()
                                finally:
                                    try:
                                        f_out.close()
                                    except OSError:
                                        pass
                                    tee_sink.close()

                            def _pipe_to_filter() -> None:
                                broken = False
                                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if use_python_zlib else None
                                try:
                                    while True:
                                        item = pipe_q.get()
                                        if item is None:
                                            break
                                        if broken:
                                            continue
                                        out_bytes = decomp.decompress(item) if decomp is not None else item
                                        if out_bytes:
                                            try:
                                                f_in.write(out_bytes)
                                            except BrokenPipeError:
                                                broken = True
                                    if not broken and decomp is not None:
                                        tail = decomp.flush()
                                        if tail:
                                            try:
                                                f_in.write(tail)
                                            except BrokenPipeError:
                                                pass
                                except BaseException as exc:
                                    tee_errors.append(exc)
                                    abort_event.set()
                                finally:
                                    try:
                                        f_in.close()
                                    except OSError:
                                        pass

                            ht = threading.Thread(target=_tee_hash_worker, name="chimera-sha256", daemon=True)
                            pt = threading.Thread(target=_pipe_to_filter, name="chimera-pipe", daemon=True)
                            dt = threading.Thread(target=_f_drain, name="chimera-filter-drain", daemon=True)
                            ht.start()
                            pt.start()
                            dt.start()
                            try:
                                with read_path.open("rb") as src:
                                    while not abort_event.is_set():
                                        chunk = src.read(chunk_bytes)
                                        if not chunk:
                                            break
                                        if not _put_with_abort(hash_q, chunk, abort_event):
                                            break
                                        if not _put_with_abort(pipe_q, chunk, abort_event):
                                            break
                            finally:
                                _send_sentinel(hash_q, abort_event)
                                _send_sentinel(pipe_q, abort_event)
                                ht.join()
                                pt.join()
                                dt.join()
                            mm2_rc = mm2_proc.wait()
                            seam_rc = seam_proc.wait()
                            filter_rc = filter_proc.wait()
                        else:
                            def _pipe_to_tee() -> None:
                                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if use_python_zlib else None
                                flt = _FastxLengthFilter(min_len) if use_python_filter else None
                                try:
                                    while True:
                                        item = pipe_q.get()
                                        if item is None:
                                            break
                                        out_bytes = decomp.decompress(item) if decomp is not None else item
                                        if flt is not None and out_bytes:
                                            out_bytes = flt.feed(out_bytes)
                                        if out_bytes:
                                            tee_sink.write(out_bytes)
                                    if not abort_event.is_set():
                                        tail = decomp.flush() if decomp is not None else b""
                                        if flt is not None:
                                            tail = (flt.feed(tail) if tail else b"") + flt.flush()
                                        if tail:
                                            tee_sink.write(tail)
                                except BaseException as exc:
                                    tee_errors.append(exc)
                                    abort_event.set()
                                finally:
                                    tee_sink.close()

                            ht = threading.Thread(target=_tee_hash_worker, name="chimera-sha256", daemon=True)
                            pt = threading.Thread(target=_pipe_to_tee, name="chimera-pipe-tee", daemon=True)
                            ht.start()
                            pt.start()
                            try:
                                with read_path.open("rb") as src:
                                    while not abort_event.is_set():
                                        chunk = src.read(chunk_bytes)
                                        if not chunk:
                                            break
                                        if not _put_with_abort(hash_q, chunk, abort_event):
                                            break
                                        if not _put_with_abort(pipe_q, chunk, abort_event):
                                            break
                            finally:
                                _send_sentinel(hash_q, abort_event)
                                _send_sentinel(pipe_q, abort_event)
                                ht.join()
                                pt.join()
                            mm2_rc = mm2_proc.wait()
                            seam_rc = seam_proc.wait()
            except BaseException:
                abort_event.set()
                for proc in (stage_proc, filter_proc, mm2_proc, seam_proc):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait()
                raise
        if hash_errors:
            raise hash_errors[0]
        if tee_errors:
            raise tee_errors[0]
        if stage_rc != 0:
            raise Q0EvidenceError(
                f"read streaming stage ({mode_name}) failed ({stage_rc}) for {read_path.name}: {_tail_text(stage_err_path)}"
            )
        if filter_rc != 0:
            raise Q0EvidenceError(
                f"read length filter failed ({filter_rc}) for {read_path.name}: {_tail_text(filter_err_path)}"
            )
        if mm2_rc != 0:
            raise Q0EvidenceError(
                f"minimap2 assay failed ({mm2_rc}) for {read_path.name}: {_tail_text(mm2_err_path)}"
            )
        if seam_rc != 0:
            raise Q0EvidenceError(
                f"minimap2 seam assay failed ({seam_rc}) for {read_path.name}: {_tail_text(seam_err_path)}"
            )
        if not hash_result:
            raise Q0EvidenceError(f"failed to compute SHA-256 for {read_path}")
        return hash_result[0]

    if uses_file_path:
        assert stage_cmd is not None
        hash_errors: list[BaseException] = []
        hash_result: list[str] = []
        filter_errors: list[BaseException] = []

        def _file_hash_worker() -> None:
            h = hashlib.sha256()
            try:
                with read_path.open("rb") as hsrc:
                    while True:
                        block = hsrc.read(chunk_bytes)
                        if not block:
                            break
                        h.update(block)
                hash_result.append(h.hexdigest())
            except BaseException as exc:
                hash_errors.append(exc)

        hash_thread = threading.Thread(target=_file_hash_worker, name="chimera-sha256", daemon=True)
        filter_thread: threading.Thread | None = None
        stage_proc: subprocess.Popen[bytes] | None = None
        filter_proc: subprocess.Popen[bytes] | None = None
        mm2_proc: subprocess.Popen[bytes] | None = None
        filter_rc = 0
        with (
            out_paf.open("wb") as paf_out,
            mm2_err_path.open("wb") as mm2_err,
            stage_err_path.open("wb") as stage_err,
            filter_err_path.open("wb") as filter_err,
        ):
            try:
                hash_thread.start()
                stage_proc = subprocess.Popen(
                    stage_cmd,
                    stdout=subprocess.PIPE,
                    stderr=stage_err,
                )
                assert stage_proc.stdout is not None
                if filter_cmd is not None:
                    filter_proc = subprocess.Popen(
                        filter_cmd,
                        stdin=stage_proc.stdout,
                        stdout=subprocess.PIPE,
                        stderr=filter_err,
                    )
                    stage_proc.stdout.close()
                    assert filter_proc.stdout is not None
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=filter_proc.stdout,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    filter_proc.stdout.close()
                elif use_python_filter:
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=subprocess.PIPE,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    assert mm2_proc.stdin is not None
                    src_pipe = stage_proc.stdout
                    dst_pipe = mm2_proc.stdin

                    def _py_filter_pump() -> None:
                        flt = _FastxLengthFilter(min_len)
                        broken = False
                        try:
                            while True:
                                buf = src_pipe.read(chunk_bytes)
                                if not buf:
                                    break
                                if broken:
                                    continue
                                out_bytes = flt.feed(buf)
                                if out_bytes:
                                    try:
                                        dst_pipe.write(out_bytes)
                                    except BrokenPipeError:
                                        broken = True
                            if not broken:
                                tail = flt.flush()
                                if tail:
                                    try:
                                        dst_pipe.write(tail)
                                    except BrokenPipeError:
                                        pass
                        except BaseException as exc:
                            filter_errors.append(exc)
                        finally:
                            try:
                                src_pipe.close()
                            except OSError:
                                pass
                            try:
                                dst_pipe.close()
                            except OSError:
                                pass

                    filter_thread = threading.Thread(
                        target=_py_filter_pump, name="chimera-lenfilter", daemon=True
                    )
                    filter_thread.start()
                else:
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=stage_proc.stdout,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    stage_proc.stdout.close()

                mm2_rc = mm2_proc.wait()
                if filter_thread is not None:
                    filter_thread.join()
                filter_rc = filter_proc.wait() if filter_proc is not None else 0
                stage_rc = stage_proc.wait()
            except BaseException:
                for proc in (stage_proc, filter_proc, mm2_proc):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait()
                raise
            finally:
                if filter_thread is not None and filter_thread.is_alive():
                    filter_thread.join()
                if hash_thread.is_alive():
                    hash_thread.join()

        if hash_errors:
            raise hash_errors[0]
        if filter_errors:
            raise filter_errors[0]
        if stage_rc != 0:
            raise Q0EvidenceError(
                f"read streaming stage ({mode_name}) failed ({stage_rc}) for {read_path.name}: {_tail_text(stage_err_path)}"
            )
        if filter_rc != 0:
            raise Q0EvidenceError(
                f"read length filter failed ({filter_rc}) for {read_path.name}: {_tail_text(filter_err_path)}"
            )
        if mm2_rc != 0:
            raise Q0EvidenceError(
                f"minimap2 assay failed ({mm2_rc}) for {read_path.name}: {_tail_text(mm2_err_path)}"
            )
        if not hash_result:
            raise Q0EvidenceError(f"failed to compute SHA-256 for {read_path}")
        return hash_result[0]

    q_depth = max(2, int(queue_chunks))
    hash_q: queue.Queue[bytes | None] = queue.Queue(maxsize=q_depth)
    pipe_q: queue.Queue[bytes | None] = queue.Queue(maxsize=q_depth)
    abort_event = threading.Event()
    hash_errors = []
    pipe_errors: list[BaseException] = []
    filter_errors = []
    hash_result = []

    with (
        read_path.open("rb") as src,
        out_paf.open("wb") as paf_out,
        mm2_err_path.open("wb") as mm2_err,
        stage_err_path.open("wb") as stage_err,
        filter_err_path.open("wb") as filter_err,
    ):
        stage_proc = None
        filter_proc = None
        mm2_proc = None
        filter_thread = None
        filter_rc = 0
        try:
            if stage_cmd is not None:
                stage_proc = subprocess.Popen(
                    stage_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stage_err,
                )
                assert stage_proc.stdout is not None
                if filter_cmd is not None:
                    filter_proc = subprocess.Popen(
                        filter_cmd,
                        stdin=stage_proc.stdout,
                        stdout=subprocess.PIPE,
                        stderr=filter_err,
                    )
                    stage_proc.stdout.close()
                    assert filter_proc.stdout is not None
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=filter_proc.stdout,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    filter_proc.stdout.close()
                elif use_python_filter:
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=subprocess.PIPE,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    assert mm2_proc.stdin is not None
                    src_pipe = stage_proc.stdout
                    dst_pipe = mm2_proc.stdin

                    def _py_stage_filter_pump() -> None:
                        flt = _FastxLengthFilter(min_len)
                        broken = False
                        try:
                            while True:
                                buf = src_pipe.read(chunk_bytes)
                                if not buf:
                                    break
                                if broken:
                                    continue
                                out_bytes = flt.feed(buf)
                                if out_bytes:
                                    try:
                                        dst_pipe.write(out_bytes)
                                    except BrokenPipeError:
                                        broken = True
                            if not broken:
                                tail = flt.flush()
                                if tail:
                                    try:
                                        dst_pipe.write(tail)
                                    except BrokenPipeError:
                                        pass
                        except BaseException as exc:
                            filter_errors.append(exc)
                            abort_event.set()
                        finally:
                            try:
                                src_pipe.close()
                            except OSError:
                                pass
                            try:
                                dst_pipe.close()
                            except OSError:
                                pass

                    filter_thread = threading.Thread(
                        target=_py_stage_filter_pump, name="chimera-lenfilter", daemon=True
                    )
                    filter_thread.start()
                else:
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=stage_proc.stdout,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    stage_proc.stdout.close()
                sink = stage_proc.stdin
            else:
                if filter_cmd is not None:
                    filter_proc = subprocess.Popen(
                        filter_cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=filter_err,
                    )
                    assert filter_proc.stdout is not None
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=filter_proc.stdout,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    filter_proc.stdout.close()
                    sink = filter_proc.stdin
                else:
                    mm2_proc = subprocess.Popen(
                        mm2_cmd,
                        stdin=subprocess.PIPE,
                        stdout=paf_out,
                        stderr=mm2_err,
                    )
                    sink = mm2_proc.stdin

            assert sink is not None
            inline_py_filter = use_python_filter and stage_cmd is None

            def _hash_worker() -> None:
                h = hashlib.sha256()
                try:
                    while True:
                        item = hash_q.get()
                        if item is None:
                            break
                        h.update(item)
                    hash_result.append(h.hexdigest())
                except BaseException as exc:
                    hash_errors.append(exc)
                    abort_event.set()

            def _pipe_worker() -> None:
                broken = False
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if use_python_zlib else None
                flt = _FastxLengthFilter(min_len) if inline_py_filter else None
                try:
                    while True:
                        item = pipe_q.get()
                        if item is None:
                            break
                        if broken:
                            continue
                        try:
                            out_bytes = decomp.decompress(item) if decomp is not None else item
                            if flt is not None and out_bytes:
                                out_bytes = flt.feed(out_bytes)
                            if out_bytes:
                                sink.write(out_bytes)
                        except BrokenPipeError:
                            broken = True
                    if not broken:
                        try:
                            tail = decomp.flush() if decomp is not None else b""
                            if flt is not None:
                                tail = (flt.feed(tail) if tail else b"") + flt.flush()
                            if tail:
                                sink.write(tail)
                        except BrokenPipeError:
                            broken = True
                except BaseException as exc:
                    pipe_errors.append(exc)
                    abort_event.set()
                finally:
                    try:
                        sink.close()
                    except OSError:
                        pass

            hash_thread = threading.Thread(target=_hash_worker, name="chimera-sha256", daemon=True)
            pipe_thread = threading.Thread(target=_pipe_worker, name="chimera-pipe", daemon=True)
            hash_thread.start()
            pipe_thread.start()

            try:
                while not abort_event.is_set():
                    chunk = src.read(chunk_bytes)
                    if not chunk:
                        break
                    if not _put_with_abort(hash_q, chunk, abort_event):
                        break
                    if not _put_with_abort(pipe_q, chunk, abort_event):
                        break
            except BaseException:
                abort_event.set()
                raise
            finally:
                _send_sentinel(hash_q, abort_event)
                _send_sentinel(pipe_q, abort_event)
                hash_thread.join()
                pipe_thread.join()

            mm2_rc = mm2_proc.wait()
            if filter_thread is not None:
                filter_thread.join()
            filter_rc = filter_proc.wait() if filter_proc is not None else 0
            stage_rc = stage_proc.wait() if stage_proc is not None else 0
        except BaseException:
            for proc in (stage_proc, filter_proc, mm2_proc):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()
            if filter_thread is not None and filter_thread.is_alive():
                filter_thread.join()
            raise

    if hash_errors:
        raise hash_errors[0]
    if pipe_errors:
        raise pipe_errors[0]
    if filter_errors:
        raise filter_errors[0]
    if stage_rc != 0:
        raise Q0EvidenceError(
            f"read streaming stage ({mode_name}) failed ({stage_rc}) for {read_path.name}: {_tail_text(stage_err_path)}"
        )
    if filter_rc != 0:
        raise Q0EvidenceError(
            f"read length filter failed ({filter_rc}) for {read_path.name}: {_tail_text(filter_err_path)}"
        )
    if mm2_rc != 0:
        raise Q0EvidenceError(
            f"minimap2 assay failed ({mm2_rc}) for {read_path.name}: {_tail_text(mm2_err_path)}"
        )
    if not hash_result:
        raise Q0EvidenceError(f"failed to compute SHA-256 for {read_path}")
    return hash_result[0]


_FAST_IDENTITY_WINDOW_BYTES = 65536  # 64 KiB head + 64 KiB tail


def fast_file_identity(path: Path) -> str:
    """O(1) deterministic 64-hex identity for >=1 MiB read libraries in non-strict mode.

    Preserves exact ``sha256_file`` when ``strict_verify()`` is enabled or the file is
    smaller than ``FAST_STAT_MIN_BYTES`` (1 MiB).
    """
    p = Path(path)
    st = p.stat()
    if strict_verify() or st.st_size < FAST_STAT_MIN_BYTES:
        return sha256_file(p)
    with p.open("rb") as handle:
        head = handle.read(_FAST_IDENTITY_WINDOW_BYTES)
        if st.st_size > _FAST_IDENTITY_WINDOW_BYTES:
            handle.seek(st.st_size - _FAST_IDENTITY_WINDOW_BYTES)
            tail = handle.read(_FAST_IDENTITY_WINDOW_BYTES)
        else:
            tail = b""
    digest = hashlib.sha256()
    digest.update(f"fast-stat:v1:{st.st_size}:{st.st_mtime_ns}:".encode("ascii"))
    digest.update(head)
    digest.update(b":")
    digest.update(tail)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Compact switch-seam panel scoring & validation (independent of breakpoint index)
# ---------------------------------------------------------------------------

SEAM_SCHEMA = "lgz_q0_seam_proof_v1"
SEAM_MIN_SPAN_ANCHOR_BP = 2_000
SEAM_MIN_CONTROLS_EACH = 5
SEAM_MIN_SPAN_MOLECULES = 3
SEAM_MAX_CONTROL_DEPTH = 500
SEAM_MAX_CANDIDATE_HITS = 25_000
SEAM_MAX_TARGETS = 128
SEAM_MAX_TOTAL_TARGET_BP = 4_000_000
SEAM_MIN_ADVANTAGE_BP = 500


def build_seam_panel_targets(
    seam_panel: Mapping[str, Sequence[str]],
    out_fasta: Path,
) -> tuple[dict[str, tuple[str, ...]], dict[str, list[str]], bool]:
    """Write a compact deduplicated FASTA for candidate switch seams and their rivals.

    Deduplicates sequence-identical targets by SHA-256 and caps total seams and target bp.
    Returns ``(target_ids_by_seam, seq_id_to_seams, capped)``.
    """
    seq_to_id: dict[str, str] = {}
    records: list[tuple[str, str]] = []
    target_ids_by_seam: dict[str, tuple[str, ...]] = {}
    seq_id_to_seams: dict[str, list[str]] = defaultdict(list)
    total_bp = 0
    capped = False

    for seam_id in sorted(seam_panel):
        if len(target_ids_by_seam) >= SEAM_MAX_TARGETS:
            capped = True
            break
        seqs = [str(s).upper() for s in seam_panel[seam_id]]
        if not seqs or not seqs[0]:
            continue
        new_bp = 0
        pending: list[tuple[str, str, str]] = []
        for s in seqs:
            digest = sha256_bytes(s.encode("ascii"))
            tid = seq_to_id.get(digest)
            if tid is None:
                tid = f"seam_seq_{digest[:16]}"
                new_bp += len(s)
            pending.append((digest, tid, s))
        if total_bp + new_bp > SEAM_MAX_TOTAL_TARGET_BP:
            capped = True
            break
        tids: list[str] = []
        for digest, tid, s in pending:
            if digest not in seq_to_id:
                seq_to_id[digest] = tid
                records.append((tid, s))
                total_bp += len(s)
            tids.append(tid)
            if seam_id not in seq_id_to_seams[tid]:
                seq_id_to_seams[tid].append(seam_id)
        target_ids_by_seam[seam_id] = tuple(tids)

    out_fasta.parent.mkdir(parents=True, exist_ok=True)
    with out_fasta.open("w", encoding="utf-8", newline="") as handle:
        for tid, seq in records:
            handle.write(f">{tid}\n")
            for pos in range(0, len(seq), 80):
                handle.write(seq[pos : pos + 80] + "\n")
    return target_ids_by_seam, dict(seq_id_to_seams), capped


def parse_seam_paf(
    paf_path: Path,
    valid_targets: set[str],
    seq_id_to_seams: Mapping[str, Sequence[str]],
    *,
    library_idx: int = 0,
    max_hits_per_seam: int = SEAM_MAX_CANDIDATE_HITS,
    min_al: int = 2 * SEAM_MIN_SPAN_ANCHOR_BP,
    min_identity: float = 0.90,
) -> tuple[list[ReadAlignment], dict[str, int]]:
    """Parse PAF hits against the compact seam panel with independent per-seam caps."""
    alignments: list[ReadAlignment] = []
    counts_by_seam: dict[str, int] = defaultdict(int)
    if not paf_path.is_file():
        return alignments, counts_by_seam
    with paf_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 12:
                continue
            target_id = parts[5]
            if target_id not in valid_targets:
                continue
            try:
                qlen, qs, qe = int(parts[1]), int(parts[2]), int(parts[3])
                tlen, ts, te = int(parts[6]), int(parts[7]), int(parts[8])
                nm, al, mq = int(parts[9]), int(parts[10]), int(parts[11])
            except ValueError:
                continue
            if al < min_al or (nm / al if al > 0 else 0.0) < min_identity:
                continue
            seam_ids = seq_id_to_seams.get(target_id, ())
            keep = False
            for sid in seam_ids:
                counts_by_seam[sid] += 1
                if counts_by_seam[sid] <= max_hits_per_seam:
                    keep = True
            if keep:
                alignments.append(
                    ReadAlignment(
                        read_id=parts[0],
                        qlen=qlen,
                        qs=qs,
                        qe=qe,
                        strand=parts[4],
                        target_id=target_id,
                        tlen=tlen,
                        ts=ts,
                        te=te,
                        nm=nm,
                        al=al,
                        mq=mq,
                        library_idx=library_idx,
                    )
                )
    return alignments, dict(counts_by_seam)


def score_seam_alignments(
    seam_id: str,
    targets: Sequence[str],
    target_ids: Sequence[str],
    alignments: Sequence[ReadAlignment],
    *,
    library_hashes: Sequence[str],
    library_presets: Sequence[str],
    assay_config: AssayConfig | None = None,
    total_hits_override: int | None = None,
    mapper_meta: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Score a hypothetical N-free switch seam against rival loci and parental controls."""
    cfg = assay_config or AssayConfig()
    dna = str(targets[0]).upper()
    rivals = [str(s).upper() for s in targets[1:]]
    primary_tid = target_ids[0]
    rival_tids = set(target_ids[1:])
    relevant_tids = {primary_tid, *rival_tids}

    tlen = len(dna)
    mid = tlen // 2
    anchor = cfg.min_anchor_bp
    span_anchor = SEAM_MIN_SPAN_ANCHOR_BP
    ctrl_l = mid // 2
    ctrl_r = mid + (tlen - mid) // 2
    min_capable_len = 2 * span_anchor

    by_read: dict[tuple[int, str], list[ReadAlignment]] = defaultdict(list)
    relevant_count = 0
    for aln in alignments:
        if aln.target_id in relevant_tids:
            relevant_count += 1
            by_read[(aln.library_idx, aln.read_id)].append(aln)

    total_hits = total_hits_override if total_hits_override is not None else relevant_count
    breaker: str | None = "max_candidate_hits" if total_hits > SEAM_MAX_CANDIDATE_HITS else None

    left_controls = 0
    right_controls = 0
    spans_by_lib: dict[int, set[str]] = defaultdict(set)
    conflicting_spans = 0
    ambiguous_spans = 0

    for (lib_idx, read_id), group in sorted(by_read.items()):
        preset = library_presets[lib_idx] if lib_idx < len(library_presets) else "map-hifi"
        is_ont = preset == "map-ont"
        min_id = cfg.ont_min_identity if is_ont else cfg.hifi_min_identity
        min_span_id = cfg.ont_min_span_identity if is_ont else cfg.hifi_min_span_identity
        comp_min_id = min(min_id, min_span_id)
        span_max_clip = cfg.max_span_clip_fraction if is_ont else cfg.hifi_max_span_clip_fraction
        control_slack = cfg.ont_edge_slack_bp if is_ont else cfg.edge_slack_bp
        control_max_clip = max(cfg.max_clip_fraction, span_max_clip)

        primary_hits = [h for h in group if h.target_id == primary_tid]
        rival_hits = [h for h in group if h.target_id in rival_tids]
        best_primary_nm = max((h.nm for h in primary_hits if h.identity >= comp_min_id), default=0)
        best_rival_nm = max((h.nm for h in rival_hits if h.identity >= comp_min_id), default=0)

        read_spanned = False
        read_ambiguous = False
        for h in primary_hits:
            if (
                h.identity >= min_span_id
                and h.ts <= mid - span_anchor
                and h.te >= mid + span_anchor
                and _clip_ok(h, span_max_clip, cfg.edge_slack_bp)
            ):
                if best_rival_nm == 0 or h.nm >= best_rival_nm + SEAM_MIN_ADVANTAGE_BP:
                    read_spanned = True
                    break
                if abs(h.nm - best_rival_nm) < SEAM_MIN_ADVANTAGE_BP:
                    read_ambiguous = True
        if read_spanned:
            spans_by_lib[lib_idx].add(read_id)
        elif read_ambiguous:
            ambiguous_spans += 1

        for r in rival_hits:
            if (
                r.identity >= min_span_id
                and r.ts <= mid - span_anchor
                and r.te >= mid + span_anchor
                and _clip_ok(r, span_max_clip, cfg.edge_slack_bp)
                and r.nm >= best_primary_nm
            ):
                conflicting_spans += 1
                break

        qlen = group[0].qlen
        if qlen >= min_capable_len:
            for h in primary_hits:
                if (
                    h.identity >= min_id
                    and h.ts <= ctrl_l - anchor
                    and h.te >= ctrl_l + anchor
                    and _clip_ok(h, control_max_clip, control_slack)
                ):
                    left_controls += 1
                    break
            for h in primary_hits:
                if (
                    h.identity >= min_id
                    and h.ts <= ctrl_r - anchor
                    and h.te >= ctrl_r + anchor
                    and _clip_ok(h, control_max_clip, control_slack)
                ):
                    right_controls += 1
                    break

    if breaker is None and max(left_controls, right_controls) > SEAM_MAX_CONTROL_DEPTH:
        breaker = "excessive_control_depth"

    same_library_spans = max((len(s) for s in spans_by_lib.values()), default=0)
    powered = breaker is None and min(left_controls, right_controls) >= SEAM_MIN_CONTROLS_EACH
    passed = powered and same_library_spans >= SEAM_MIN_SPAN_MOLECULES and conflicting_spans == 0

    body: dict[str, object] = {
        "schema": SEAM_SCHEMA,
        "seam_id": seam_id,
        "target_sha256": sha256_bytes(dna.encode("ascii")),
        "rival_sha256s": [sha256_bytes(r.encode("ascii")) for r in rivals],
        "target_bp": tlen,
        "libraries": list(library_hashes),
        "presets": list(library_presets),
        "mapper": dict(mapper_meta or {}),
        "thresholds": {
            "min_controls_each": SEAM_MIN_CONTROLS_EACH,
            "min_span_molecules": SEAM_MIN_SPAN_MOLECULES,
            "min_span_anchor_bp": SEAM_MIN_SPAN_ANCHOR_BP,
            "max_control_depth": SEAM_MAX_CONTROL_DEPTH,
            "max_candidate_hits": SEAM_MAX_CANDIDATE_HITS,
            "min_advantage_bp": SEAM_MIN_ADVANTAGE_BP,
        },
        "counts": {
            "left_controls": left_controls,
            "right_controls": right_controls,
            "spanning_molecules": sum(len(s) for s in spans_by_lib.values()),
            "same_library_spans": same_library_spans,
            "spans_by_library": [len(spans_by_lib.get(i, ())) for i in range(len(library_hashes))],
            "conflicting_spans": conflicting_spans,
            "ambiguous_spans": ambiguous_spans,
            "total_hits": total_hits,
        },
        "truncated": total_hits > relevant_count,
        "saturated": total_hits > SEAM_MAX_CANDIDATE_HITS,
        "breaker": breaker,
        "powered": powered,
        "passed": passed,
    }
    body["evidence_sha256"] = sha256_bytes(canonical_json(body).encode("utf-8"))
    return body


def seam_support(
    seam_id: str,
    targets: Sequence[str],
    evidence: Mapping[str, object] | None,
) -> int:
    """Validate bound seam proof and return spanning molecule support (0 to abstain).

    Missing optional evidence returns 0 cleanly. Malformed or altered bound evidence
    raises ``Q0EvidenceError`` (fail-closed integrity error).
    """
    if evidence is None:
        return 0
    if not isinstance(evidence, Mapping):
        raise Q0EvidenceError("seam proof must be a mapping")
    if evidence.get("schema") != SEAM_SCHEMA or evidence.get("seam_id") != seam_id:
        raise Q0EvidenceError("seam proof schema or identity mismatch")
    if not targets:
        raise Q0EvidenceError("seam targets cannot be empty")
    dna = str(targets[0]).upper()
    rivals = [str(r).upper() for r in targets[1:]]
    if (
        evidence.get("target_sha256") != sha256_bytes(dna.encode("ascii"))
        or evidence.get("rival_sha256s") != [sha256_bytes(r.encode("ascii")) for r in rivals]
        or evidence.get("target_bp") != len(dna)
    ):
        raise Q0EvidenceError("seam proof target binding mismatch")
    expected_digest = evidence.get("evidence_sha256")
    if not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise Q0EvidenceError("invalid seam proof evidence_sha256")
    body = {k: v for k, v in evidence.items() if k != "evidence_sha256"}
    if sha256_bytes(canonical_json(body).encode("utf-8")) != expected_digest:
        raise Q0EvidenceError("seam proof digest mismatch (tampered evidence)")
    libs = evidence.get("libraries")
    presets = evidence.get("presets")
    if (
        not isinstance(libs, list)
        or not libs
        or not all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in libs)
        or not isinstance(presets, list)
        or len(presets) != len(libs)
        or not all(p in {"map-hifi", "map-ont"} for p in presets)
    ):
        raise Q0EvidenceError("invalid seam proof library bindings")
    thresholds = evidence.get("thresholds")
    counts = evidence.get("counts")
    if not isinstance(thresholds, Mapping) or not isinstance(counts, Mapping):
        raise Q0EvidenceError("invalid seam proof thresholds or counts")
    for key in ("left_controls", "right_controls", "spanning_molecules", "same_library_spans", "conflicting_spans", "ambiguous_spans", "total_hits"):
        val = counts.get(key)
        if type(val) is not int or val < 0:
            raise Q0EvidenceError(f"invalid seam proof count: {key}")
    if (
        thresholds.get("min_controls_each", 0) < SEAM_MIN_CONTROLS_EACH
        or thresholds.get("min_span_molecules", 0) < SEAM_MIN_SPAN_MOLECULES
        or thresholds.get("min_span_anchor_bp", 0) < SEAM_MIN_SPAN_ANCHOR_BP
        or thresholds.get("max_control_depth", SEAM_MAX_CONTROL_DEPTH + 1) > SEAM_MAX_CONTROL_DEPTH
        or thresholds.get("max_candidate_hits", SEAM_MAX_CANDIDATE_HITS + 1) > SEAM_MAX_CANDIDATE_HITS
    ):
        raise Q0EvidenceError("weakened seam proof thresholds")
    lc = counts["left_controls"]
    rc = counts["right_controls"]
    total_hits = counts["total_hits"]
    same_lib = counts["same_library_spans"]
    conflicts = counts["conflicting_spans"]
    expected_breaker = (
        "max_candidate_hits"
        if total_hits > thresholds["max_candidate_hits"]
        else ("excessive_control_depth" if max(lc, rc) > thresholds["max_control_depth"] else None)
    )
    expected_powered = expected_breaker is None and min(lc, rc) >= thresholds["min_controls_each"]
    expected_passed = expected_powered and same_lib >= thresholds["min_span_molecules"] and conflicts == 0
    if (
        evidence.get("breaker") != expected_breaker
        or evidence.get("powered") is not expected_powered
        or evidence.get("passed") is not expected_passed
    ):
        raise Q0EvidenceError("inconsistent seam proof verdict")
    return same_lib if expected_passed else 0


def compact_assay_diagnostics(report: Mapping[str, object], *, max_items: int = 256) -> dict[str, object]:
    """Extract a bounded, JSON-serializable summary of per-junction diagnostics for selection persistence."""
    items = []
    assessments = report.get("assessments") or ()
    for entry in assessments[:max_items]:
        cand = entry.get("candidate") or {}
        assay = entry.get("assay") or {}
        items.append(
            {
                "dataset": cand.get("dataset"),
                "contig": cand.get("contig"),
                "kind": cand.get("kind"),
                "left_edge": cand.get("left_edge"),
                "right_edge": cand.get("right_edge"),
                "powered": assay.get("powered"),
                "credible_spans": assay.get("credible_spans"),
                "left_controls": assay.get("left_controls"),
                "right_controls": assay.get("right_controls"),
                "left_alternative": assay.get("left_alternative"),
                "right_alternative": assay.get("right_alternative"),
                "repeat_breaker_reason": assay.get("repeat_breaker_reason"),
                "outward_control_rescued": assay.get("outward_control_rescued"),
                "diagnostics": assay.get("diagnostics"),
            }
        )
    return {
        "schema": "cgat.q0_assay_diagnostics_summary.v1",
        "candidate_count": int(report.get("candidate_count", 0)),
        "proposed_count": int(report.get("proposed_count", 0)),
        "skipped_count": int(report.get("skipped_count", 0)),
        "truncated": len(assessments) > max_items,
        "items": items,
    }


def run_local_read_assay(
    assessments: Sequence[OpposingAssessment],
    read_libraries: Sequence[Path],
    *,
    fasta_paths: Mapping[str, Path],
    fai_paths: Mapping[str, Path | None] | None = None,
    sequences: Mapping[tuple[str, str], object] | None = None,
    library_hashes: Mapping[Path, str] | None = None,
    preset: str = "auto",
    threads: int = 4,
    memory_gb: float | None = None,
    work_dir: Path | None = None,
    assay_config: AssayConfig | None = None,
    minimap2_bin: str = "minimap2",
    samtools_bin: str = "samtools",
    min_read_len: int = 0,
    seam_panel: Mapping[str, Sequence[str]] | None = None,
    seam_results_out: dict[str, dict[str, object]] | None = None,
) -> list[AssayMetrics]:
    """Stage 3: Run concurrent single-pass streaming local minimap2 read assay for all candidates."""
    has_seams = bool(seam_panel)
    if not assessments and not has_seams:
        return []
    if not read_libraries:
        raise Q0EvidenceError("local read assay requires at least one read library")

    cfg = assay_config or AssayConfig()
    resolved_libs = [Path(p).resolve() for p in read_libraries]
    for path in resolved_libs:
        if not path.is_file() or not os.access(path, os.R_OK):
            raise Q0EvidenceError(f"read library is unavailable: {path}")

    lib_presets = [infer_read_preset(path, preset) for path in resolved_libs]

    created_temp: Path | None = None
    if work_dir is None:
        created_temp = Path(tempfile.mkdtemp(prefix="cgat_chimera_assay_"))
        run_dir = created_temp
    else:
        run_dir = Path(work_dir)
        run_dir.mkdir(parents=True, exist_ok=True)

    try:
        target_fasta = run_dir / "local_chimera_targets.fa"
        specs = (
            build_local_assay_targets(
                assessments,
                target_fasta,
                fasta_paths=fasta_paths,
                fai_paths=fai_paths,
                sequences=sequences,
                assay_config=cfg,
            )
            if assessments
            else []
        )

        seam_fasta = run_dir / "local_seam_targets.fa"
        seam_target_ids: dict[str, tuple[str, ...]] = {}
        seam_seq_to_seams: dict[str, list[str]] = {}
        if has_seams and seam_panel is not None:
            seam_target_ids, seam_seq_to_seams, _seam_capped = build_seam_panel_targets(
                seam_panel, seam_fasta
            )
        valid_seam_targets = set(seam_seq_to_seams)

        active_specs = [s for s in specs if s.pre_breaker_reason is None]
        valid_targets: set[str] = set()
        specs_by_target: dict[str, TargetSpec] = {}
        for spec in active_specs:
            valid_targets.add(spec.junc_id)
            specs_by_target[spec.junc_id] = spec
            if spec.alt_left_id:
                valid_targets.add(spec.alt_left_id)
                specs_by_target[spec.alt_left_id] = spec
            if spec.alt_right_id:
                valid_targets.add(spec.alt_right_id)
                specs_by_target[spec.alt_right_id] = spec
            if spec.ctrl_left_id:
                valid_targets.add(spec.ctrl_left_id)
                specs_by_target[spec.ctrl_left_id] = spec
            if spec.ctrl_right_id:
                valid_targets.add(spec.ctrl_right_id)
                specs_by_target[spec.ctrl_right_id] = spec

        all_alignments: list[ReadAlignment] = []
        total_hits_by_cand: dict[int, int] = defaultdict(int)
        all_seam_alignments: list[ReadAlignment] = []
        total_hits_by_seam: dict[str, int] = defaultdict(int)
        lib_hashes: list[str] = []
        min_span_len = 2 * min(cfg.min_anchor_bp, cfg.min_span_anchor_bp)
        seam_min_al = 2 * SEAM_MIN_SPAN_ANCHOR_BP

        if active_specs or valid_seam_targets:
            total_threads = max(1, int(threads))
            workers = (
                min(len(resolved_libs), max(1, total_threads // 2))
                if len(resolved_libs) > 1 and total_threads >= 2
                else 1
            )
            base_t, extra_t = divmod(total_threads, workers)
            slot_threads = [base_t + (1 if s < extra_t else 0) for s in range(workers)]
            per_worker_mem_gb = (
                max(1.0, float(memory_gb) / workers) if memory_gb is not None else None
            )

            def _assay_one(
                idx: int,
                lib_path: Path,
                lib_preset: str,
                lib_threads: int,
            ) -> tuple[str, list[ReadAlignment], dict[int, int], list[ReadAlignment], dict[str, int]]:
                out_paf = run_dir / f"assay_lib_{idx}.paf"
                seam_paf = run_dir / f"seam_assay_lib_{idx}.paf"
                is_ont = lib_preset == "map-ont"
                if is_ont:
                    min_chain = max(40, min(200, int(0.2 * min_span_len)))
                    min_dp = max(40, min(400, int(0.4 * min_span_len)))
                    k_opt, w_opt, max_sec = None, None, 5
                    seam_chain, seam_dp = 200, 400
                elif min_span_len >= 1_000:
                    # Q30 HiFi reads (>=95% identity, >=1 kb span): -k 25 -w 25 -m 800 -s 800 -N 2
                    # gives ~2.7x faster exact -c alignment on repeat-rich genomes (e.g. maize LTRs)
                    # while keeping primary + top-2 secondary (junc/altL/altR) competition lossless.
                    min_chain = 800
                    min_dp = 800
                    k_opt, w_opt, max_sec = 25, 25, 2
                    seam_chain, seam_dp = 800, 800
                else:
                    min_chain = max(40, min(400, int(0.4 * min_span_len)))
                    min_dp = max(40, min(600, int(0.6 * min_span_len)))
                    k_opt, w_opt, max_sec = None, None, 5
                    seam_chain, seam_dp = 400, 600
                if active_specs and valid_seam_targets:
                    streamed_digest = stream_hash_and_align_library(
                        lib_path,
                        target_fasta,
                        out_paf,
                        preset=lib_preset,
                        threads=lib_threads,
                        memory_gb=per_worker_mem_gb,
                        minimap2_bin=minimap2_bin,
                        samtools_bin=samtools_bin,
                        chunk_bytes=cfg.stream_chunk_bytes,
                        queue_chunks=cfg.stream_queue_chunks,
                        min_chain_score=min_chain,
                        min_dp_score=min_dp,
                        min_read_len=min_read_len,
                        kmer_size=k_opt,
                        window_size=w_opt,
                        max_secondary=max_sec,
                        secondary_target_fasta=seam_fasta,
                        secondary_out_paf=seam_paf,
                        secondary_min_chain_score=seam_chain,
                        secondary_min_dp_score=seam_dp,
                        secondary_max_secondary=5,
                    )
                elif active_specs:
                    streamed_digest = stream_hash_and_align_library(
                        lib_path,
                        target_fasta,
                        out_paf,
                        preset=lib_preset,
                        threads=lib_threads,
                        memory_gb=per_worker_mem_gb,
                        minimap2_bin=minimap2_bin,
                        samtools_bin=samtools_bin,
                        chunk_bytes=cfg.stream_chunk_bytes,
                        queue_chunks=cfg.stream_queue_chunks,
                        min_chain_score=min_chain,
                        min_dp_score=min_dp,
                        min_read_len=min_read_len,
                        kmer_size=k_opt,
                        window_size=w_opt,
                        max_secondary=max_sec,
                    )
                else:
                    streamed_digest = stream_hash_and_align_library(
                        lib_path,
                        seam_fasta,
                        seam_paf,
                        preset=lib_preset,
                        threads=lib_threads,
                        memory_gb=per_worker_mem_gb,
                        minimap2_bin=minimap2_bin,
                        samtools_bin=samtools_bin,
                        chunk_bytes=cfg.stream_chunk_bytes,
                        queue_chunks=cfg.stream_queue_chunks,
                        min_chain_score=seam_chain,
                        min_dp_score=seam_dp,
                        min_read_len=min_read_len,
                        max_secondary=5,
                    )
                expected = library_hashes.get(lib_path) if library_hashes else None
                if expected is not None and expected != streamed_digest:
                    raise Q0EvidenceError(f"read library changed during streaming assay: {lib_path}")
                min_id_floor = (
                    min(cfg.ont_min_identity, cfg.ont_min_span_identity)
                    if is_ont
                    else min(cfg.hifi_min_identity, cfg.hifi_min_span_identity)
                )
                if active_specs:
                    lib_alns, lib_counts = parse_assay_paf(
                        out_paf,
                        valid_targets,
                        library_idx=idx,
                        max_hits_per_candidate=cfg.max_candidate_hits,
                        specs_by_target=specs_by_target,
                        is_ont=is_ont,
                        min_al=min_span_len,
                        min_identity=min_id_floor,
                        assay_config=cfg,
                    )
                else:
                    lib_alns, lib_counts = [], {}
                if valid_seam_targets:
                    s_alns, s_counts = parse_seam_paf(
                        seam_paf,
                        valid_seam_targets,
                        seam_seq_to_seams,
                        library_idx=idx,
                        max_hits_per_seam=SEAM_MAX_CANDIDATE_HITS,
                        min_al=seam_min_al,
                        min_identity=min_id_floor,
                    )
                else:
                    s_alns, s_counts = [], {}
                return streamed_digest, lib_alns, lib_counts, s_alns, s_counts

            ordered_results: list[
                tuple[str, list[ReadAlignment], dict[int, int], list[ReadAlignment], dict[str, int]] | None
            ] = [None] * len(resolved_libs)

            if workers == 1:
                for idx, (lib_path, lib_preset) in enumerate(zip(resolved_libs, lib_presets)):
                    ordered_results[idx] = _assay_one(idx, lib_path, lib_preset, total_threads)
            else:
                pool = ThreadPoolExecutor(max_workers=workers)
                futures = {}
                try:
                    for idx, (lib_path, lib_preset) in enumerate(zip(resolved_libs, lib_presets)):
                        lib_t = slot_threads[idx % workers]
                        futures[pool.submit(_assay_one, idx, lib_path, lib_preset, lib_t)] = idx
                    for future in as_completed(futures):
                        idx = futures[future]
                        ordered_results[idx] = future.result()
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
                finally:
                    pool.shutdown(wait=True, cancel_futures=True)

            for entry in ordered_results:
                assert entry is not None
                streamed_digest, lib_alns, lib_counts, s_alns, s_counts = entry
                lib_hashes.append(streamed_digest)
                all_alignments.extend(lib_alns)
                for cand_idx, count in lib_counts.items():
                    total_hits_by_cand[cand_idx] += count
                all_seam_alignments.extend(s_alns)
                for sid, count in s_counts.items():
                    total_hits_by_seam[sid] += count
        else:
            for lib_path in resolved_libs:
                digest = library_hashes.get(lib_path) if library_hashes else None
                if digest is None:
                    digest = fast_file_identity(lib_path)
                lib_hashes.append(digest)

        if seam_results_out is not None and seam_panel is not None:
            mapper_meta = {"tool": "minimap2", "max_secondary": 5}
            for sid, tids in seam_target_ids.items():
                seam_results_out[sid] = score_seam_alignments(
                    sid,
                    seam_panel[sid],
                    tids,
                    all_seam_alignments,
                    library_hashes=lib_hashes,
                    library_presets=lib_presets,
                    assay_config=cfg,
                    total_hits_override=total_hits_by_seam.get(sid, 0),
                    mapper_meta=mapper_meta,
                )

        return [
            score_junction_alignments(
                spec,
                all_alignments,
                library_hashes=lib_hashes,
                library_presets=lib_presets,
                assay_config=cfg,
                total_hits_override=total_hits_by_cand.get(spec.candidate_index, 0),
            )
            for spec in specs
        ]
    finally:
        if created_temp is not None:
            shutil.rmtree(created_temp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Certificate emission & end-to-end workspace orchestration
# ---------------------------------------------------------------------------


def build_breakpoint_certificate(
    assessments: Sequence[OpposingAssessment],
    assays: Sequence[AssayMetrics],
    *,
    reference_sha256: str,
    fasta_hashes: Mapping[str, str],
    paf_hashes: Mapping[str, str],
    only_admitted: bool = False,
    config: ChimeraConfig | None = None,
    read_first: bool = False,
) -> dict[str, object]:
    """Emit a deterministic, hash-bound ``lgz_q0_reviewed_breakpoints_v1`` certificate."""
    if len(assessments) != len(assays):
        raise ValueError("assessments and assays length mismatch")
    cfg = config or ChimeraConfig()

    evaluated: list[tuple[CandidateJunction, dict[str, object], bool]] = []
    for assessment, metrics in zip(assessments, assays):
        cand = assessment.candidate
        read_evidence = read_evidence_eligible(cand, cfg)
        read_first_admission = bool(
            read_first and not read_evidence and not assessment.has_opposing_consensus
        )
        item = {
            "dataset": cand.dataset,
            "contig": cand.contig,
            "source_fasta_sha256": fasta_hashes[cand.dataset],
            "paf_sha256": paf_hashes[cand.dataset],
            "left": {
                "target": cand.left_target,
                "strand": cand.left_strand,
                "edge": int(cand.left_edge),
            },
            "right": {
                "target": cand.right_target,
                "strand": cand.right_strand,
                "edge": int(cand.right_edge),
            },
            **({"kind": cand.kind} if cand.is_wide_bracket else {}),
            "shared_junction": bool(assessment.shared_junction),
            "opposing_assemblies": [
                {
                    "dataset": w.dataset,
                    "method": w.method,
                    "fasta_sha256": fasta_hashes[w.dataset],
                    "left_contig": w.left_contig,
                    "right_contig": w.right_contig,
                    **(
                        {"collinear_separation_bp": int(w.collinear_separation_bp)}
                        if (w.left_contig == w.right_contig and w.collinear_separation_bp is not None)
                        else {}
                    ),
                }
                for w in assessment.opposing_witnesses
            ],
            "assay": metrics.to_certificate_dict(),
        }
        if read_evidence:
            item["admission"] = READ_EVIDENCE_ADMISSION
            item["arms_bp"] = {"left": int(cand.left_arm_bp), "right": int(cand.right_arm_bp)}
        elif read_first_admission:
            item["admission"] = READ_FIRST_ADMISSION

        admit = True
        if only_admitted:
            opposing_methods: set[str] = set()
            seen_digests: set[str] = set()
            source_digest = fasta_hashes[cand.dataset]
            for w in assessment.opposing_witnesses:
                digest = fasta_hashes[w.dataset]
                distinct_or_sep = (
                    w.left_contig != w.right_contig
                    or (
                        cand.is_intra_chromosomal
                        and w.collinear_separation_bp is not None
                        and w.collinear_separation_bp >= MIN_INTRA_WITNESS_SEPARATION_BP
                    )
                )
                if (
                    digest != source_digest
                    and digest not in seen_digests
                    and w.method
                    and w.method not in opposing_methods
                    and w.left_contig
                    and w.right_contig
                    and distinct_or_sep
                ):
                    opposing_methods.add(w.method)
                    seen_digests.add(digest)
            admit = is_junction_admitted(
                read_evidence=read_evidence,
                read_first_admission=read_first_admission,
                is_internal_collapse=cand.is_internal_collapse,
                is_intra_rearrangement=cand.is_intra_rearrangement,
                is_wide_translocation=cand.is_wide_translocation,
                shared_junction=bool(item["shared_junction"]),
                opposing_method_count=len(opposing_methods),
                powered=bool(metrics.powered),
                credible_spans=int(metrics.credible_spans),
                left_controls=int(metrics.left_controls),
                right_controls=int(metrics.right_controls),
                left_alternative=int(metrics.left_alternative),
                right_alternative=int(metrics.right_alternative),
                bracket_bp=cand.bracket_bp,
            )
        evaluated.append((cand, item, admit))

    if only_admitted:
        # Match q0_breakpoints.review() strict cross-chromosome parent atomicity exactly.
        failed_cross_parents = {
            (cand.dataset, cand.contig)
            for cand, _item, admit in evaluated
            if not cand.is_intra_chromosomal and not admit
        }
        junctions = [
            item
            for cand, item, admit in evaluated
            if admit and (cand.is_intra_chromosomal or (cand.dataset, cand.contig) not in failed_cross_parents)
        ]
    else:
        junctions = [item for _cand, item, _admit in evaluated]

    junctions.sort(
        key=lambda j: (
            str(j["dataset"]),
            str(j["contig"]),
            min(int(j["left"]["edge"]), int(j["right"]["edge"])),
            max(int(j["left"]["edge"]), int(j["right"]["edge"])),
        )
    )
    return {
        "schema": SCHEMA,
        "reference_sha256": reference_sha256,
        "junctions": junctions,
    }


def _load_workspace_inputs(
    server_dir: Path,
) -> tuple[
    list[dict[str, str]],
    Path,
    dict[str, int],
    dict[str, Path],
    dict[str, Path | None],
    dict[str, Path],
    dict[str, dict[str, int]],
]:
    server_dir = server_dir.resolve()
    metadata_dir = workspace_join(server_dir, "metadata")
    datasets = read_tsv(metadata_dir / "datasets.tsv")
    ref_rows = read_tsv(metadata_dir / "reference.tsv")
    if len(ref_rows) != 1:
        raise Q0EvidenceError("reference.tsv must contain exactly one row")
    ref_row = ref_rows[0]
    reference_fasta = workspace_join(server_dir, ref_row["fasta_relpath"])
    ref_fai = workspace_join(server_dir, ref_row["fai_relpath"]) if ref_row.get("fai_relpath") else None
    reference_lengths = read_fasta_lengths(reference_fasta, ref_fai)

    fasta_paths: dict[str, Path] = {}
    fai_paths: dict[str, Path | None] = {}
    paf_paths: dict[str, Path] = {}
    dataset_lengths: dict[str, dict[str, int]] = {}
    for row in datasets:
        ds = row["dataset_name"]
        fasta = workspace_join(server_dir, row["fasta_relpath"])
        fai = workspace_join(server_dir, row["fai_relpath"]) if row.get("fai_relpath") else None
        paf = workspace_join(server_dir, "runs", f"{ds}_vs_ref", "result.paf")
        if not paf.is_file():
            raise Q0EvidenceError(f"dataset-vs-ref PAF is missing: {paf}")
        fasta_paths[ds] = fasta
        fai_paths[ds] = fai
        paf_paths[ds] = paf
        dataset_lengths[ds] = read_fasta_lengths(fasta, fai)
    return datasets, reference_fasta, reference_lengths, fasta_paths, fai_paths, paf_paths, dataset_lengths


def analyze_workspace_pafs(
    server_dir: Path,
    *,
    datasets: Sequence[Mapping[str, str]] | None = None,
    reference_lengths: Mapping[str, int] | None = None,
    paf_paths: Mapping[str, Path] | None = None,
    dataset_lengths: Mapping[str, Mapping[str, int]] | None = None,
    fasta_hashes: Mapping[str, str] | None = None,
    config: ChimeraConfig | None = None,
    flank_cap: int = 50_000,
    keep_cigar: bool = True,
) -> dict[str, object]:
    """Run pure-PAF Stage 1 + Stage 2 analysis across all datasets in a workspace."""
    cfg = config or ChimeraConfig()
    server_dir = server_dir.resolve()
    if datasets is None or reference_lengths is None or paf_paths is None or dataset_lengths is None:
        ds_rows, _ref_fa, ref_lens, _fa_paths, _fai_paths, pafs, ds_lens = _load_workspace_inputs(server_dir)
    else:
        ds_rows = list(datasets)
        ref_lens = dict(reference_lengths)
        pafs = dict(paf_paths)
        ds_lens = {ds: dict(lens) for ds, lens in dataset_lengths.items()}

    excluded = secondary_refs(server_dir, ref_lens)
    primary_refs = {t: n for t, n in ref_lens.items() if t not in excluded}

    parsed_by_ds: dict[str, tuple[dict[str, list[PafHit]], dict[str, list[tuple[int, int, bool]]]]] = {}
    dataset_hits: dict[str, dict[str, list[PafHit]]] = {}
    dataset_methods: dict[str, str] = {}

    for row in ds_rows:
        ds = row["dataset_name"]
        parsed = parse_dataset_paf(
            ds,
            pafs[ds],
            primary_refs,
            ds_lens[ds],
            keep_cigar=keep_cigar,
        )
        parsed_by_ds[ds] = parsed
        dataset_hits[ds] = parsed[0]
        dataset_methods[ds] = infer_assembler_method(
            ds,
            row.get("assembler", ""),
            list(ds_lens[ds].keys()),
        )

    all_candidates: list[CandidateJunction] = []
    all_skipped: list[SkippedCandidate] = []
    for row in ds_rows:
        ds = row["dataset_name"]
        cands, skips = discover_chimera_candidates(
            ds,
            pafs[ds],
            primary_refs,
            ds_lens[ds],
            config=cfg,
            parsed_paf=parsed_by_ds[ds],
        )
        all_candidates.extend(cands)
        all_skipped.extend(skips)

    assessments = [
        assess_opposing_assemblies(
            cand,
            dataset_methods=dataset_methods,
            dataset_hits=dataset_hits,
            dataset_lengths=ds_lens,
            fasta_hashes=fasta_hashes,
            config=cfg,
            flank_cap=flank_cap,
        )
        for cand in all_candidates
    ]

    return {
        "primary_references": primary_refs,
        "excluded_references": sorted(excluded),
        "dataset_methods": dataset_methods,
        "candidates": all_candidates,
        "skipped": all_skipped,
        "assessments": assessments,
    }


def generate_q0_breakpoints_certificate(
    server_dir: Path,
    read_libraries: Sequence[Path],
    *,
    datasets: Sequence[Mapping[str, str]] | None = None,
    reference_fasta: Path | None = None,
    reference_lengths: Mapping[str, int] | None = None,
    reference_sha256: str | None = None,
    fasta_paths: Mapping[str, Path] | None = None,
    fai_paths: Mapping[str, Path | None] | None = None,
    fasta_hashes: Mapping[str, str] | None = None,
    paf_paths: Mapping[str, Path] | None = None,
    paf_hashes: Mapping[str, str] | None = None,
    sequences: Mapping[tuple[str, str], object] | None = None,
    library_hashes: Mapping[Path, str] | None = None,
    preset: str = "auto",
    threads: int = 4,
    memory_gb: float | None = None,
    work_dir: Path | None = None,
    chimera_config: ChimeraConfig | None = None,
    assay_config: AssayConfig | None = None,
    only_admitted: bool = False,
    short_circuit_no_opposing: bool = False,
    minimap2_bin: str | None = None,
    samtools_bin: str = "samtools",
    ont_reads: Sequence[Path] = (),
    seam_panel: Mapping[str, Sequence[str]] | None = None,
) -> tuple[dict[str, object] | None, dict[str, object]]:
    """Run Stages 1-3 end-to-end and return ``(certificate_doc_or_None, report_dict)``.

    When ``short_circuit_no_opposing=True`` (used by default auto-enable mode in
    ``lgz_prepare_inputs``), zero opposing-consensus candidates returns
    ``(None, report)`` immediately WITHOUT opening, hashing, or aligning any read file.
    """
    server_dir = server_dir.resolve()
    if (
        datasets is None
        or reference_fasta is None
        or reference_lengths is None
        or fasta_paths is None
        or paf_paths is None
    ):
        ds_rows, ref_fa, ref_lens, fa_paths, fai_map, pafs, ds_lens = _load_workspace_inputs(server_dir)
    else:
        ds_rows = list(datasets)
        ref_fa = Path(reference_fasta)
        ref_lens = dict(reference_lengths)
        fa_paths = dict(fasta_paths)
        fai_map = dict(fai_paths) if fai_paths is not None else {ds: None for ds in fa_paths}
        pafs = dict(paf_paths)
        if sequences is not None:
            ds_lens = defaultdict(dict)
            for (ds, ctg), seq in sequences.items():
                ds_lens[ds][ctg] = len(seq)
        else:
            ds_lens = {ds: read_fasta_lengths(fa_paths[ds], fai_map.get(ds)) for ds in fa_paths}

    acfg = assay_config or AssayConfig()
    stage12 = analyze_workspace_pafs(
        server_dir,
        datasets=ds_rows,
        reference_lengths=ref_lens,
        paf_paths=pafs,
        dataset_lengths=ds_lens,
        fasta_hashes=fasta_hashes,
        config=chimera_config,
        flank_cap=acfg.flank_bp,
        keep_cigar=True,
    )
    has_reads = bool(read_libraries or ont_reads)
    all_assessments: list[OpposingAssessment] = stage12["assessments"]
    selected = (
        select_proposed_parent_assessments(all_assessments, chimera_config, read_first=has_reads)
        if short_circuit_no_opposing
        else all_assessments
    )

    has_seams = bool(seam_panel)
    if short_circuit_no_opposing and not selected and not has_seams:
        report = {
            "schema": "cgat.q0_chimera_assay_report.v1",
            "server_dir": str(server_dir),
            "dataset_methods": stage12["dataset_methods"],
            "candidate_count": len(all_assessments),
            "proposed_count": 0,
            "short_circuited": True,
            "skipped_count": len(stage12["skipped"]),
            "admitted_contigs": {},
            "skipped": [asdict(s) for s in stage12["skipped"]],
            "assessments": [],
            "review_diagnostics": [],
            "seam_assays": {},
        }
        return None, report

    ref_hash = reference_sha256 or sha256_file(ref_fa)
    fa_hashes = (
        dict(fasta_hashes)
        if fasta_hashes is not None
        else {ds: sha256_file(path) for ds, path in fa_paths.items()}
    )
    p_hashes = (
        dict(paf_hashes)
        if paf_hashes is not None
        else {ds: sha256_file(path) for ds, path in pafs.items()}
    )

    resolved_mm2 = resolve_minimap2(server_dir, explicit=minimap2_bin, paf_paths=pafs)
    if (selected or has_seams) and not resolved_mm2:
        raise Q0EvidenceError("minimap2 executable not found")

    direct_ont_set = (
        {
            i
            for i, assessment in enumerate(selected)
            if (
                assessment.candidate.is_wide_bracket
                and assessment.candidate.bracket_bp > acfg.ont_direct_min_bracket_bp
                and (has_reads or (not assessment.shared_junction and len(assessment.distinct_opposing_methods) >= 2))
            )
        }
        if (selected and ont_reads)
        else set()
    )
    hifi_indices = [i for i in range(len(selected)) if i not in direct_ont_set] if read_libraries else []
    assays_opt: list[AssayMetrics | None] = [None] * len(selected)
    seam_assays: dict[str, dict[str, object]] = {}
    if read_libraries and (hifi_indices or has_seams):
        hifi_assays = run_local_read_assay(
            [selected[i] for i in hifi_indices],
            read_libraries,
            fasta_paths=fa_paths,
            fai_paths=fai_map,
            sequences=sequences,
            library_hashes=library_hashes,
            preset=preset,
            threads=threads,
            memory_gb=memory_gb,
            work_dir=work_dir,
            assay_config=acfg,
            minimap2_bin=resolved_mm2 or "minimap2",
            samtools_bin=samtools_bin,
            seam_panel=seam_panel if has_seams else None,
            seam_results_out=seam_assays if has_seams else None,
        )
        for orig_idx, hifi_metrics in zip(hifi_indices, hifi_assays):
            assays_opt[orig_idx] = hifi_metrics
    elif (not read_libraries) and ont_reads and has_seams and not selected:
        # ONT-only explicit routing for switch-seam targets; never label ONT as HiFi.
        run_local_read_assay(
            [],
            ont_reads,
            fasta_paths=fa_paths,
            fai_paths=fai_map,
            sequences=sequences,
            library_hashes=library_hashes,
            preset="map-ont",
            threads=threads,
            memory_gb=memory_gb,
            work_dir=work_dir,
            assay_config=acfg,
            minimap2_bin=resolved_mm2 or "minimap2",
            samtools_bin=samtools_bin,
            seam_panel=seam_panel,
            seam_results_out=seam_assays,
        )

    if selected and ont_reads:
        ont_fallback_indices = [
            i
            for i, assessment in enumerate(selected)
            if (
                (
                    i in direct_ont_set
                    and (
                        assays_opt[i] is None
                        or (
                            not assays_opt[i].powered
                            and assays_opt[i].credible_spans == 0
                            and assays_opt[i].repeat_breaker_reason is None
                        )
                    )
                )
                or (
                    assays_opt[i] is not None
                    and not assays_opt[i].powered
                    and assays_opt[i].credible_spans == 0
                    and assays_opt[i].repeat_breaker_reason is None
                    and assessment.candidate.is_wide_bracket
                    and (
                        assessment.candidate.bracket_bp > MAX_BRACKET_BP
                        or assays_opt[i].outward_control_rescued
                        or assessment.candidate.bracket_bp >= 5_000
                    )
                    and (has_reads or (not assessment.shared_junction and len(assessment.distinct_opposing_methods) >= 2))
                )
            )
        ]
        if ont_fallback_indices:
            ont_work_dir = (work_dir / "ont_wide_bracket") if work_dir is not None else None
            span_anchor = min(acfg.min_anchor_bp, acfg.min_span_anchor_bp)
            min_span_capable = min(
                selected[i].candidate.bracket_bp + 2 * span_anchor
                for i in ont_fallback_indices
            )
            all_have_hifi_alt = all(
                assays_opt[i] is not None
                and assays_opt[i].repeat_breaker_reason is None
                and min(assays_opt[i].left_alternative, assays_opt[i].right_alternative)
                >= (
                    ULTRA_WIDE_MIN_ALT_EACH
                    if selected[i].candidate.bracket_bp > ULTRA_WIDE_BRACKET_BP
                    else 3
                )
                for i in ont_fallback_indices
            )
            if acfg.ont_fallback_min_read_len > 0:
                if all_have_hifi_alt:
                    ont_min_read_len = max(
                        acfg.ont_fallback_min_read_len,
                        int(0.85 * min_span_capable),
                    )
                else:
                    ont_min_read_len = min(min_span_capable, acfg.ont_fallback_min_read_len)
            else:
                ont_min_read_len = 0
            ont_assays = run_local_read_assay(
                [selected[i] for i in ont_fallback_indices],
                ont_reads,
                fasta_paths=fa_paths,
                fai_paths=fai_map,
                sequences=sequences,
                library_hashes=library_hashes,
                preset="map-ont",
                threads=threads,
                memory_gb=memory_gb,
                work_dir=ont_work_dir,
                assay_config=acfg,
                minimap2_bin=resolved_mm2 or "minimap2",
                samtools_bin=samtools_bin,
                min_read_len=ont_min_read_len,
            )
            for orig_idx, ont_metrics in zip(ont_fallback_indices, ont_assays):
                existing = assays_opt[orig_idx]
                if existing is None:
                    assays_opt[orig_idx] = ont_metrics
                elif (
                    ont_metrics.powered
                    and existing.credible_spans == 0
                    and ont_metrics.repeat_breaker_reason is None
                ):
                    assays_opt[orig_idx] = ont_metrics
                elif existing.repeat_breaker_reason is None and ont_metrics.repeat_breaker_reason is None:
                    assays_opt[orig_idx] = _merge_hifi_and_ont_metrics(
                        existing,
                        ont_metrics,
                        bracket_bp=selected[orig_idx].candidate.bracket_bp,
                        cfg=acfg,
                    )
                elif ont_metrics.powered:
                    assays_opt[orig_idx] = ont_metrics
    if not selected:
        report = {
            "schema": "cgat.q0_chimera_assay_report.v1",
            "server_dir": str(server_dir),
            "dataset_methods": stage12["dataset_methods"],
            "candidate_count": len(all_assessments),
            "proposed_count": 0,
            "short_circuited": False,
            "skipped_count": len(stage12["skipped"]),
            "admitted_contigs": {},
            "skipped": [asdict(s) for s in stage12["skipped"]],
            "assessments": [],
            "review_diagnostics": [],
            "seam_assays": seam_assays,
        }
        report["assay_diagnostics"] = compact_assay_diagnostics(report)
        return None, report

    assays = [m for m in assays_opt if m is not None]
    cert = build_breakpoint_certificate(
        selected,
        assays,
        reference_sha256=ref_hash,
        fasta_hashes=fa_hashes,
        paf_hashes=p_hashes,
        only_admitted=only_admitted,
        config=chimera_config,
        read_first=has_reads,
    )

    flat_lengths = {(ds, ctg): length for ds, ctg_map in ds_lens.items() for ctg, length in ctg_map.items()}
    cuts, review_diags = review(
        cert,
        ref_hash,
        fa_hashes,
        p_hashes,
        flat_lengths,
        set(stage12["primary_references"]),
    )

    report = {
        "schema": "cgat.q0_chimera_assay_report.v1",
        "server_dir": str(server_dir),
        "dataset_methods": stage12["dataset_methods"],
        "candidate_count": len(all_assessments),
        "proposed_count": len(selected),
        "short_circuited": False,
        "skipped_count": len(stage12["skipped"]),
        "admitted_contigs": {f"{ds}:{ctg}": [list(pair) for pair in pairs] for (ds, ctg), pairs in sorted(cuts.items())},
        "skipped": [asdict(s) for s in stage12["skipped"]],
        "assessments": [
            {
                "candidate": asdict(a.candidate),
                "candidate_method": a.candidate_method,
                "shared_junction": a.shared_junction,
                "shared_datasets": list(a.shared_datasets),
                "distinct_opposing_methods": list(a.distinct_opposing_methods),
                "opposing_witnesses": [asdict(w) for w in a.opposing_witnesses],
                "assay": asdict(m),
            }
            for a, m in zip(selected, assays)
        ],
        "review_diagnostics": review_diags,
        "seam_assays": seam_assays,
    }
    report["assay_diagnostics"] = compact_assay_diagnostics(report)
    return cert, report


# ---------------------------------------------------------------------------
# Standalone CLI
# ---------------------------------------------------------------------------


def _serialize_dry_run_report(server_dir: Path, stage12: dict[str, object]) -> dict[str, object]:
    assessments: list[OpposingAssessment] = stage12["assessments"]
    skipped: list[SkippedCandidate] = stage12["skipped"]
    return {
        "schema": "cgat.q0_chimera_dry_run.v1",
        "server_dir": str(server_dir.resolve()),
        "dataset_methods": stage12["dataset_methods"],
        "primary_reference_count": len(stage12["primary_references"]),
        "excluded_references": stage12["excluded_references"],
        "candidate_count": len(assessments),
        "opposing_consensus_count": sum(1 for a in assessments if a.has_opposing_consensus),
        "skipped_count": len(skipped),
        "candidates": [
            {
                "candidate": asdict(a.candidate),
                "bracket": list(a.candidate.bracket),
                "bracket_bp": a.candidate.bracket_bp,
                "candidate_method": a.candidate_method,
                "shared_junction": a.shared_junction,
                "shared_datasets": list(a.shared_datasets),
                "distinct_opposing_methods": list(a.distinct_opposing_methods),
                "has_opposing_consensus": a.has_opposing_consensus,
                "opposing_witnesses": [asdict(w) for w in a.opposing_witnesses],
            }
            for a in assessments
        ],
        "skipped": [asdict(s) for s in skipped],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Automatic Q0 cross-chromosome chimera discovery and read-verified breakpoint certificate generator"
    )
    parser.add_argument("--server-dir", required=True, type=Path, help="CGAT server workspace directory")
    parser.add_argument(
        "--reads",
        action="append",
        default=[],
        type=Path,
        help="Raw long-read library (FASTA/FASTQ[.gz]/BAM) for Stage 3 local read assay",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pure-PAF Stage 1+2 candidate discovery and opposing-assembly audit only (no read alignment)",
    )
    parser.add_argument(
        "--preset",
        choices=("auto", "map-hifi", "map-ont"),
        default="auto",
        help="minimap2 preset for Stage 3 local read assay (default: auto)",
    )
    parser.add_argument("--minimap2", default=None, help="Explicit path to minimap2 executable")
    parser.add_argument("--threads", type=int, default=4, help="Threads for local minimap2 alignment")
    parser.add_argument("--memory-gb", type=float, default=None, help="Memory budget in GiB for minimap2 -K batch scaling")
    parser.add_argument("--work-dir", type=Path, help="Working directory for temporary Stage 3 target/PAF files")
    parser.add_argument("--out", type=Path, help="Output JSON path for reviewed certificate (or dry-run report)")
    parser.add_argument("--report-out", type=Path, help="Optional JSON path for detailed diagnostic report")
    parser.add_argument(
        "--only-admitted",
        action="store_true",
        help="Emit only junctions passing all 4 acceptance gates into the certificate JSON",
    )
    parser.add_argument("--min-arm-bp", type=int, default=ChimeraConfig.min_arm_bp)
    parser.add_argument("--max-bracket-bp", type=int, default=ChimeraConfig.max_bracket_bp)
    parser.add_argument("--flank-bp", type=int, default=AssayConfig.flank_bp)
    args = parser.parse_args(argv)

    chimera_cfg = ChimeraConfig(min_arm_bp=args.min_arm_bp, max_bracket_bp=args.max_bracket_bp)
    assay_cfg = AssayConfig(flank_bp=args.flank_bp)

    if args.dry_run or not args.reads:
        stage12 = analyze_workspace_pafs(
            args.server_dir,
            config=chimera_cfg,
            flank_cap=assay_cfg.flank_bp,
            keep_cigar=True,
        )
        payload = _serialize_dry_run_report(args.server_dir, stage12)
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8", newline="")
        if args.report_out:
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text(text, encoding="utf-8", newline="")
        if not args.out:
            print(text, end="")
        return 0

    cert, report = generate_q0_breakpoints_certificate(
        args.server_dir,
        args.reads,
        preset=args.preset,
        threads=args.threads,
        memory_gb=args.memory_gb,
        work_dir=args.work_dir,
        chimera_config=chimera_cfg,
        assay_config=assay_cfg,
        only_admitted=args.only_admitted,
        minimap2_bin=args.minimap2,
    )
    cert_text = json.dumps(cert, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(cert_text, encoding="utf-8", newline="")
    else:
        print(cert_text, end="")
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
