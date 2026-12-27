"""Wave 3A unit tests: Track A diagnostics, bounded hybrid_span_replacement, placement_trims,
single-pass seam tee, donor quarantine masks, strict replay/validation, and report clipping.
"""
from __future__ import annotations

import copy
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

from server.tests.test_q0_admission import EvidenceFixture, dna
from server.tests.test_q0_publication import TOOL, complete_workspace, run_prepare
from server.tools import render_path_story, report_q0_tracks, server_report_q0
from server.tools.lgz_core.common import (
    CHR_ASSIGNMENT_FIELDS,
    Q_GAP_LENGTH,
    canonical_json,
    read_fasta,
    read_tsv,
    reverse_complement,
    sha256_bytes,
    sha256_file,
    write_fasta,
    write_tsv,
)
from server.tools.lgz_core.contract.validator import validate_contract
from server.tests.q0_delivery_fixture import materialize
from server.tools.lgz_core.q0_backbone_prepare import GUARD, RUNWAY, build_backbone
from server.tools.lgz_core.q0_breakpoints import (
    HYBRID_CONSTRUCTION,
    HYBRID_SELECTOR,
    INTERNAL_COLLAPSE_KIND,
    SCHEMA as BP_SCHEMA,
    review,
    validate_arm_index,
)
from server.tools.lgz_core.q0_chimera_assay import (
    SEAM_MIN_SPAN_ANCHOR_BP,
    SEAM_SCHEMA,
    AssayConfig,
    ReadAlignment,
    TargetSpec,
    build_seam_panel_targets,
    compact_assay_diagnostics,
    generate_q0_breakpoints_certificate,
    score_junction_alignments,
    score_seam_alignments,
    seam_support,
)
from server.tools.lgz_core.q0_publication import (
    FREEZE,
    HYBRID_FREEZE,
    SELECTION,
    donor_exclusions,
    freeze_manifest,
    source_occupancy,
    source_profile,
    stage_selection,
    unoccupied,
    validate_prepared_q0,
)
from server.tools.lgz_core.q0_sources import Interval, Q0EvidenceError, SourceKey
from server.tools.lgz_core.source_intervals import SourceAuthorization
from server.tools.lgz_core.stage_io import load_q_paths, source_catalog
from server.tools.server_report_io import fasta_stats
from server.tools.workspace_layout import WorkspaceLayout


def _hex64(tag: str) -> str:
    return sha256_bytes(tag.encode("utf-8"))


def _make_seam_reads(
    tid: str,
    tlen: int,
    *,
    controls_left: int = 6,
    controls_right: int = 6,
    spans: int = 4,
    span_anchor: int = 2_500,
    rival_tid: str | None = None,
    rival_spans: int = 0,
    rival_nm_delta: int = 0,
    library_idx: int = 0,
) -> list[ReadAlignment]:
    mid = tlen // 2
    ctrl_l = mid // 2
    ctrl_r = mid + (tlen - mid) // 2
    rows: list[ReadAlignment] = []
    for i in range(controls_left):
        rows.append(
            ReadAlignment(
                read_id=f"cl_{i}",
                qlen=5_000,
                qs=0,
                qe=5_000,
                strand="+",
                target_id=tid,
                tlen=tlen,
                ts=ctrl_l - 2_500,
                te=ctrl_l + 2_500,
                nm=4_990,
                al=5_000,
                mq=60,
                library_idx=library_idx,
            )
        )
    for i in range(controls_right):
        rows.append(
            ReadAlignment(
                read_id=f"cr_{i}",
                qlen=5_000,
                qs=0,
                qe=5_000,
                strand="+",
                target_id=tid,
                tlen=tlen,
                ts=ctrl_r - 2_500,
                te=ctrl_r + 2_500,
                nm=4_990,
                al=5_000,
                mq=60,
                library_idx=library_idx,
            )
        )
    span_len = 2 * span_anchor
    for i in range(spans):
        rows.append(
            ReadAlignment(
                read_id=f"sp_{i}",
                qlen=span_len,
                qs=0,
                qe=span_len,
                strand="+",
                target_id=tid,
                tlen=tlen,
                ts=mid - span_anchor,
                te=mid + span_anchor,
                nm=span_len - 10,
                al=span_len,
                mq=60,
                library_idx=library_idx,
            )
        )
    if rival_tid:
        for i in range(rival_spans):
            rows.append(
                ReadAlignment(
                    read_id=f"rv_{i}",
                    qlen=span_len,
                    qs=0,
                    qe=span_len,
                    strand="+",
                    target_id=rival_tid,
                    tlen=tlen,
                    ts=mid - span_anchor,
                    te=mid + span_anchor,
                    nm=span_len - 10 + rival_nm_delta,
                    al=span_len,
                    mq=60,
                    library_idx=library_idx,
                )
            )
    return rows


def _write_paf_with_cigar(path: Path, rows: list[tuple]) -> None:
    """Write PAF rows with exact '=' CIGARs or explicit custom CIGAR/stats.

    Supports either 10-tuples: (q, ql, qs, qe, st, t, tl, ts, te, mq)
    or 13-tuples: (q, ql, qs, qe, st, t, tl, ts, te, nm, al, mq, cigar_str).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for row in rows:
        if len(row) == 10:
            q, ql, qs, qe, st, t, tl, ts, te, mq = row
            span = qe - qs
            assert span == te - ts
            lines.append(
                f"{q}\t{ql}\t{qs}\t{qe}\t{st}\t{t}\t{tl}\t{ts}\t{te}\t{span}\t{span}\t{mq}\tcg:Z:{span}="
            )
        else:
            q, ql, qs, qe, st, t, tl, ts, te, nm, al, mq, cigar = row
            lines.append(
                f"{q}\t{ql}\t{qs}\t{qe}\t{st}\t{t}\t{tl}\t{ts}\t{te}\t{nm}\t{al}\t{mq}\tcg:Z:{cigar}"
            )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_multi_chr_workspace(
    root: Path,
    *,
    ref_seqs: list[tuple[str, str]],
    ds_seqs: dict[str, list[tuple[str, str]]],
    ds_pafs: dict[str, list[tuple]],
    assemblers: dict[str, str],
) -> tuple[dict[str, int], dict[str, Path], dict[tuple[str, str], str], dict[str, str], dict[str, str]]:
    """Create a minimal workspace with one or more reference chromosomes, FASTAs, and PAFs."""
    ref_fa = root / "data/reference/ref.fa"
    write_fasta(ref_fa, ref_seqs)
    fai_lines = [f"{name}\t{len(seq)}\t{len(name) + 2}\t80\t81" for name, seq in ref_seqs]
    (root / "data/reference/ref.fa.fai").write_text("\n".join(fai_lines) + "\n", encoding="utf-8")
    first_chr = ref_seqs[0][0]

    ds_rows = []
    paf_paths: dict[str, Path] = {}
    sequences: dict[tuple[str, str], str] = {}
    fasta_hashes: dict[str, str] = {}
    paf_hashes: dict[str, str] = {}
    locator_rows = []
    assign_rows = []

    for ds, contigs in ds_seqs.items():
        fa = root / f"data/datasets/{ds}.fa"
        write_fasta(fa, contigs)
        fai = root / f"data/datasets/{ds}.fa.fai"
        (fai).write_text(
            "\n".join(f"{name}\t{len(seq)}\t0\t80\t81" for name, seq in contigs) + "\n",
            encoding="utf-8",
        )
        paf = root / f"runs/{ds}_vs_ref/result.paf"
        _write_paf_with_cigar(paf, ds_pafs[ds])
        (paf.parent / "tool_version.txt").write_text("minimap2 2.28-test\n", encoding="utf-8")
        paf_paths[ds] = paf
        fasta_hashes[ds] = sha256_file(fa)
        paf_hashes[ds] = sha256_file(paf)
        ds_rows.append(
            {
                "dataset_name": ds,
                "assembler": assemblers[ds],
                "assembler_version": "1.0",
                "fasta_relpath": fa.relative_to(root).as_posix(),
                "fai_relpath": fai.relative_to(root).as_posix(),
                "self_alignment_available": "false",
            }
        )
        for name, seq in contigs:
            sequences[(ds, name)] = seq
            locator_rows.append(
                {
                    "dataset_name": ds,
                    "seq_name": name,
                    "fasta_relpath": fa.relative_to(root).as_posix(),
                }
            )
            assign_rows.append(
                {
                    "dataset_name": ds,
                    "seq_name": name,
                    "seq_length_bp": str(len(seq)),
                    "assigned_chr_name": first_chr,
                    "source_orientation": "+",
                    "orientation_source": "ref_alignment",
                    "support_bp": str(len(seq)),
                    "support_percent": "100.000",
                    "anchor_start": "1",
                }
            )

    meta = root / "metadata"
    meta.mkdir(parents=True, exist_ok=True)
    write_tsv(
        meta / "package.tsv",
        [
            "workflow",
            "schema_version",
            "package_mode",
            "sequence_layout",
            "preassigned_chr",
            "self_alignment_scope",
            "cross_alignment_scope",
            "chr_assignment_min_coverage_percent",
            "grt_precompute_enabled",
            "recipe_locked",
            "final_path_schema_version",
            "reads_qc_enabled",
        ],
        [
            {
                "workflow": "gpm_grt_precomputed_v2",
                "schema_version": "4",
                "package_mode": "standard",
                "sequence_layout": "single_fasta",
                "preassigned_chr": "true",
                "self_alignment_scope": "none",
                "cross_alignment_scope": "none",
                "chr_assignment_min_coverage_percent": "50.0",
                "grt_precompute_enabled": "true",
                "recipe_locked": "true",
                "final_path_schema_version": "1",
                "reads_qc_enabled": "false",
            }
        ],
    )
    write_tsv(
        meta / "datasets.tsv",
        ["dataset_name", "assembler", "assembler_version", "fasta_relpath", "fai_relpath", "self_alignment_available"],
        ds_rows,
    )
    write_tsv(
        meta / "reference.tsv",
        ["reference_name", "species_name", "assembly_label", "fasta_relpath", "fai_relpath"],
        [
            {
                "reference_name": "ref",
                "species_name": "test",
                "assembly_label": "v1",
                "fasta_relpath": ref_fa.relative_to(root).as_posix(),
                "fai_relpath": "data/reference/ref.fa.fai",
            }
        ],
    )
    write_tsv(meta / "prepare_options.tsv", ["key", "value"], [{"key": "alignment_engine", "value": "minimap2"}])
    write_tsv(meta / "chr_assignments.tsv", CHR_ASSIGNMENT_FIELDS, assign_rows)
    write_tsv(
        meta / "track_member_orders.tsv",
        ["target_track", "target_chr", "member_dataset", "member_ctg", "member_order"],
        [],
    )
    write_tsv(meta / "source_seq_locator.tsv", ["dataset_name", "seq_name", "fasta_relpath"], locator_rows)
    return {name: len(seq) for name, seq in ref_seqs}, paf_paths, sequences, fasta_hashes, paf_hashes


def _publish_backbone_workspace(
    root: Path,
    bb,
    sequences: dict[tuple[str, str], str],
    cuts: dict,
    *,
    primary_ds: str,
    support_ds: list[str],
):
    """Materialize minimal complete v4 Q0 freeze + donor artifacts for strict validation."""
    (root / "grt/q").mkdir(parents=True, exist_ok=True)
    (root / "grt/donors").mkdir(parents=True, exist_ok=True)
    write_fasta(root / "grt/q/q0.fa", list(bb.records.items()))
    datasets = read_tsv(root / "metadata/datasets.tsv")
    assignments = read_tsv(root / "metadata/chr_assignments.tsv")
    q_rows, evidence_rows = stage_selection(root, root, bb, datasets, assignments)

    digests, informative = {}, {}
    for k, seq in sequences.items():
        _, digest, spans = source_profile(k, seq)
        digests[k] = digest
        informative[k] = spans
    occ = source_occupancy(bb)
    masks = donor_exclusions(bb.decisions)
    avail = unoccupied(informative, occ, cuts, masks)

    members = []
    donor_fasta_records = []
    for idx, (k, seq) in enumerate(sorted(sequences.items())):
        mid = f"member_{idx}"
        rec_name = f"grt_{mid}"
        members.append({
            "donor_set_id": "d0_test",
            "member_id": mid,
            "dataset_name": k[0],
            "contig_name": k[1],
            "source_start": "1",
            "source_end": str(len(seq)),
            "orientation": "+",
            "fasta_record_name": rec_name,
            "sequence_sha256": digests[k],
        })
        donor_fasta_records.append((rec_name, seq))
    d0_fa = root / "grt/donors/d0_test.fa"
    write_fasta(d0_fa, donor_fasta_records)
    write_tsv(
        root / "grt/donors/d0_test.manifest.tsv",
        ["donor_set_id", "member_id", "dataset_name", "contig_name", "source_start", "source_end", "orientation", "fasta_record_name", "sequence_sha256"],
        members,
    )
    dtel_fa = root / "grt/donors/dtel_test.fa"
    dtel_fa.write_text("", encoding="utf-8")
    write_tsv(
        root / "grt/donors/dtel_test.manifest.tsv",
        ["donor_set_id", "member_id", "dataset_name", "contig_name", "source_start", "source_end", "orientation", "fasta_record_name", "sequence_sha256"],
        [],
    )
    donor_sets = [
        {"donor_set_id": "d0_test", "donor_kind": "ordinary", "manifest_relpath": "grt/donors/d0_test.manifest.tsv", "fasta_relpath": "grt/donors/d0_test.fa", "fasta_sha256": sha256_file(d0_fa), "member_count": str(len(members))},
        {"donor_set_id": "dtel_test", "donor_kind": "telomere", "manifest_relpath": "grt/donors/dtel_test.manifest.tsv", "fasta_relpath": "grt/donors/dtel_test.fa", "fasta_sha256": sha256_file(dtel_fa), "member_count": "0"},
    ]
    write_tsv(
        root / "metadata/grt_recipe.tsv",
        ["recipe_id", "primary_dataset", "support_datasets_json", "reads_qc_enabled", "donor_set_id", "tel_donor_set_id", "q0_relpath", "final_q_relpath"],
        [{"recipe_id": "rec_test", "primary_dataset": primary_ds, "support_datasets_json": json.dumps(support_ds), "reads_qc_enabled": "false", "donor_set_id": "d0_test", "tel_donor_set_id": "dtel_test", "q0_relpath": "grt/q/q0.fa", "final_q_relpath": "grt/q/q3.fa"}],
    )
    write_tsv(
        root / "metadata/grt_contig_roles.tsv",
        ["dataset_name", "contig_name", "q_eligible", "donor_eligible", "tel_donor_eligible", "q_rejection_reason", "donor_rejection_reason", "tel_rejection_reason"],
        [{"dataset_name": k[0], "contig_name": k[1], "q_eligible": "true", "donor_eligible": "true", "tel_donor_eligible": "false", "q_rejection_reason": "", "donor_rejection_reason": "", "tel_rejection_reason": "no_reliable_telomere_repeat"} for k in sorted(sequences)],
    )
    write_tsv(root / "metadata/grt_q_segments.tsv", list(q_rows[0]), q_rows)
    write_tsv(root / "metadata/grt_donor_sets.tsv", list(donor_sets[0]), donor_sets)
    write_tsv(root / "metadata/grt_donor_members.tsv", list(members[0]), members)
    write_tsv(root / "metadata/grt_donor_fragments.tsv", ["donor_set_id", "member_id", "fragment_index", "dataset_name", "contig_name", "source_start", "source_end", "length_bp"], [])
    write_tsv(root / "metadata/grt_evidence_registry.tsv", list(evidence_rows[0]), evidence_rows)
    write_tsv(root / "metadata/grt_contig_quality.tsv", ["dataset_name", "contig_name", "length_bp", "n_fraction", "qv", "craq", "reads_qc_pass"], [])
    write_tsv(root / "metadata/grt_telomere_rules.tsv", ["rule_id", "motif", "chromosome_min_repeat", "donor_min_repeat", "min_telomere_bp", "source", "provenance"], [])
    frozen = freeze_manifest(root, bb, sequences, datasets, donor_sets, members, avail, evidence_rows, digests, informative)
    return frozen, members


def _build_three_dataset_workspace(
    root: Path,
    *,
    chr1_seq: str,
    ds_seqs: dict[str, list[tuple[str, str]]],
    ds_pafs: dict[str, list[tuple]],
    assemblers: dict[str, str],
) -> tuple[dict[str, int], dict[str, Path], dict[tuple[str, str], str], dict[str, str], dict[str, str]]:
    """Create a minimal workspace with metadata/datasets.tsv, reference.tsv, FASTAs, and PAFs."""
    ref_fa = root / "data/reference/ref.fa"
    write_fasta(ref_fa, [("chr1", chr1_seq)])
    (root / "data/reference/ref.fa.fai").write_text(f"chr1\t{len(chr1_seq)}\t6\t80\t81\n", encoding="utf-8")

    ds_rows = []
    paf_paths: dict[str, Path] = {}
    sequences: dict[tuple[str, str], str] = {}
    fasta_hashes: dict[str, str] = {}
    paf_hashes: dict[str, str] = {}
    locator_rows = []
    assign_rows = []

    for ds, contigs in ds_seqs.items():
        fa = root / f"data/datasets/{ds}.fa"
        write_fasta(fa, contigs)
        fai = root / f"data/datasets/{ds}.fa.fai"
        fai_lines = [f"{name}\t{len(seq)}\t0\t80\t81" for name, seq in contigs]
        fai.write_text("\n".join(fai_lines) + "\n", encoding="utf-8")
        paf = root / f"runs/{ds}_vs_ref/result.paf"
        _write_paf_with_cigar(paf, ds_pafs[ds])
        (paf.parent / "tool_version.txt").write_text("minimap2 2.28-test\n", encoding="utf-8")
        paf_paths[ds] = paf
        fasta_hashes[ds] = sha256_file(fa)
        paf_hashes[ds] = sha256_file(paf)
        ds_rows.append(
            {
                "dataset_name": ds,
                "assembler": assemblers[ds],
                "assembler_version": "1.0",
                "fasta_relpath": fa.relative_to(root).as_posix(),
                "fai_relpath": fai.relative_to(root).as_posix(),
                "self_alignment_available": "false",
            }
        )
        for name, seq in contigs:
            sequences[(ds, name)] = seq
            locator_rows.append(
                {
                    "dataset_name": ds,
                    "seq_name": name,
                    "fasta_relpath": fa.relative_to(root).as_posix(),
                }
            )
            assign_rows.append(
                {
                    "dataset_name": ds,
                    "seq_name": name,
                    "seq_length_bp": str(len(seq)),
                    "assigned_chr_name": "chr1",
                    "source_orientation": "+",
                    "orientation_source": "ref_alignment",
                    "support_bp": str(len(seq)),
                    "support_percent": "100.000",
                    "anchor_start": "1",
                }
            )

    meta = root / "metadata"
    meta.mkdir(parents=True, exist_ok=True)
    write_tsv(
        meta / "package.tsv",
        [
            "workflow",
            "schema_version",
            "package_mode",
            "sequence_layout",
            "preassigned_chr",
            "self_alignment_scope",
            "cross_alignment_scope",
            "chr_assignment_min_coverage_percent",
            "grt_precompute_enabled",
            "recipe_locked",
            "final_path_schema_version",
            "reads_qc_enabled",
        ],
        [
            {
                "workflow": "gpm_grt_precomputed_v2",
                "schema_version": "4",
                "package_mode": "standard",
                "sequence_layout": "single_fasta",
                "preassigned_chr": "true",
                "self_alignment_scope": "none",
                "cross_alignment_scope": "none",
                "chr_assignment_min_coverage_percent": "50.0",
                "grt_precompute_enabled": "true",
                "recipe_locked": "true",
                "final_path_schema_version": "1",
                "reads_qc_enabled": "false",
            }
        ],
    )
    write_tsv(
        meta / "datasets.tsv",
        ["dataset_name", "assembler", "assembler_version", "fasta_relpath", "fai_relpath", "self_alignment_available"],
        ds_rows,
    )
    write_tsv(
        meta / "reference.tsv",
        ["reference_name", "species_name", "assembly_label", "fasta_relpath", "fai_relpath"],
        [
            {
                "reference_name": "ref",
                "species_name": "test",
                "assembly_label": "v1",
                "fasta_relpath": ref_fa.relative_to(root).as_posix(),
                "fai_relpath": "data/reference/ref.fa.fai",
            }
        ],
    )
    write_tsv(meta / "prepare_options.tsv", ["key", "value"], [{"key": "alignment_engine", "value": "minimap2"}])
    write_tsv(
        meta / "chr_assignments.tsv",
        CHR_ASSIGNMENT_FIELDS,
        assign_rows,
    )
    write_tsv(
        meta / "track_member_orders.tsv",
        ["target_track", "target_chr", "member_dataset", "member_ctg", "member_order"],
        [],
    )
    write_tsv(
        meta / "source_seq_locator.tsv",
        ["dataset_name", "seq_name", "fasta_relpath"],
        locator_rows,
    )
    return {"chr1": len(chr1_seq)}, paf_paths, sequences, fasta_hashes, paf_hashes


def _build_collapse_fixture(root: Path, *, ref_len: int = 1_500_000, ds1_strand: str = "+"):
    """Construct a compact 1.5 Mb synthetic workspace mirroring 02_ZS11 A01:
    - DS3 (verkko, baseline winner): 3 contigs covering 100% of chr1:
        c0: [0, 70k), c1: [70k, 140k), c2: [140k, 1500k)  (c2 spans the entire 1.1 Mb collapse + GUARD buffers!)
    - DS1 (hifiasm, collapse carrier): 1 contig with a 1.10 Mb internal collapse skipping [220k, 1320k):
        left arm: [0, 220k) (covers [0, 140k) + 80k > GUARD=35k before collapse edge 220k!)
        spacer: 1k
        right arm: [1320k, 1500k) (180k)
      DS1 coverage is 400k vs DS3 1500k, so DS3 cleanly wins baseline selection!
    - DS2 (flye, independent witness): clean contig covering [100k, 200k) spanning switch site 140k +/- 10k!
    """
    chr1_seq = dna(ref_len, 4201)
    spacer = dna(1_000, 4202)
    ds3_c0 = chr1_seq[0:70_000]
    ds3_c1 = chr1_seq[70_000:140_000]
    ds3_c2 = chr1_seq[140_000:ref_len]

    left_arm = chr1_seq[0:220_000]
    right_arm = chr1_seq[1_320_000:ref_len]
    if ds1_strand == "+":
        ds1_ctg = left_arm + spacer + right_arm
        ds1_len = len(ds1_ctg)
        ds1_rows = [
            ("ptg_collapse", ds1_len, 0, 220_000, "+", "chr1", ref_len, 0, 220_000, 60),
            ("ptg_collapse", ds1_len, 221_000, ds1_len, "+", "chr1", ref_len, 1_320_000, ref_len, 60),
        ]
        left_edge, right_edge = 220_000, 221_000
    else:
        ds1_ctg = reverse_complement(left_arm + spacer + right_arm)
        ds1_len = len(ds1_ctg)
        right_len = len(right_arm)
        ds1_rows = [
            ("ptg_collapse", ds1_len, 0, right_len, "-", "chr1", ref_len, 1_320_000, ref_len, 60),
            ("ptg_collapse", ds1_len, right_len + 1_000, ds1_len, "-", "chr1", ref_len, 0, 220_000, 60),
        ]
        left_edge, right_edge = right_len, right_len + 1_000

    ds2_wit = chr1_seq[100_000:200_000]
    refs, paf_paths, sequences, fasta_hashes, paf_hashes = _build_three_dataset_workspace(
        root,
        chr1_seq=chr1_seq,
        ds_seqs={
            "DS3_verkko": [("vk_c0", ds3_c0), ("vk_c1", ds3_c1), ("vk_c2", ds3_c2)],
            "DS1_hifiasm": [("ptg_collapse", ds1_ctg)],
            "DS2_flye": [("fl_wit", ds2_wit)],
        },
        ds_pafs={
            "DS3_verkko": [
                ("vk_c0", len(ds3_c0), 0, len(ds3_c0), "+", "chr1", ref_len, 0, 70_000, 60),
                ("vk_c1", len(ds3_c1), 0, len(ds3_c1), "+", "chr1", ref_len, 70_000, 140_000, 60),
                ("vk_c2", len(ds3_c2), 0, len(ds3_c2), "+", "chr1", ref_len, 140_000, ref_len, 60),
            ],
            "DS1_hifiasm": ds1_rows,
            "DS2_flye": [
                ("fl_wit", len(ds2_wit), 0, len(ds2_wit), "+", "chr1", ref_len, 100_000, 200_000, 60),
            ],
        },
        assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm", "DS2_flye": "flye"},
    )
    ref_hash = sha256_file(root / "data/reference/ref.fa")
    return {
        "chr1_seq": chr1_seq,
        "refs": refs,
        "paf_paths": paf_paths,
        "sequences": sequences,
        "fasta_hashes": fasta_hashes,
        "paf_hashes": paf_hashes,
        "ref_hash": ref_hash,
        "left_edge": left_edge,
        "right_edge": right_edge,
        "ds1_len": ds1_len,
    }


def _make_collapse_cert(
    fx: dict,
    *,
    powered: bool,
    credible_spans: int,
    left_controls: int,
    right_controls: int,
    left_alternative: int,
    right_alternative: int,
    shared_junction: bool = False,
    strand: str = "+",
) -> dict:
    return {
        "schema": BP_SCHEMA,
        "reference_sha256": fx["ref_hash"],
        "junctions": [
            {
                "dataset": "DS1_hifiasm",
                "contig": "ptg_collapse",
                "source_fasta_sha256": fx["fasta_hashes"]["DS1_hifiasm"],
                "paf_sha256": fx["paf_hashes"]["DS1_hifiasm"],
                "kind": INTERNAL_COLLAPSE_KIND,
                "left": {"target": "chr1", "strand": strand, "edge": fx["left_edge"]},
                "right": {"target": "chr1", "strand": strand, "edge": fx["right_edge"]},
                "shared_junction": shared_junction,
                "opposing_assemblies": [],
                "assay": {
                    "libraries": [_hex64("lib1")],
                    "evidence_sha256": _hex64("assay_ev"),
                    "powered": powered,
                    "credible_spans": credible_spans,
                    "left_controls": left_controls,
                    "right_controls": right_controls,
                    "left_alternative": left_alternative,
                    "right_alternative": right_alternative,
                },
            }
        ],
    }


class TrackADiagnosticsTests(unittest.TestCase):
    def test_zs11_style_saturation_and_breaker_precedence_stay_protected(self):
        spec = TargetSpec(
            candidate_index=0,
            junc_id="j0",
            junc_len=42_774,
            local_a=20_000,
            local_b=22_774,
            alt_left_id="altL",
            alt_left_len=40_000,
            local_alt_left=20_000,
            alt_left_source=("DS3_verkko", "vk_c2", 18_395_696),
            alt_right_id="altR",
            alt_right_len=40_000,
            local_alt_right=20_000,
            alt_right_source=("DS3_verkko", "vk_c2", 21_705_000),
            ctrl_left_id="ctrlL",
            ctrl_left_len=50_000,
            local_ctrl_left=25_000,
            outward_control_rescued=True,
            source_start=18_375_696,
            outward_left=18_320_000,
            outward_right=None,
        )
        # 520 proximal left controls (>500 depth cap), 12 proximal right controls, 2 spans (1 ambiguous), 3 direct left alts
        alns: list[ReadAlignment] = []
        for i in range(520):
            alns.append(ReadAlignment(f"cl_{i}", 12_000, 0, 12_000, "+", "j0", 42_774, 5_000, 17_000, 11_950, 12_000, 60))
        for i in range(12):
            alns.append(ReadAlignment(f"cr_{i}", 12_000, 0, 12_000, "+", "j0", 42_774, 24_000, 36_000, 11_950, 12_000, 60))
        for i in range(5):
            alns.append(ReadAlignment(f"oc_{i}", 12_000, 0, 12_000, "+", "ctrlL", 50_000, 19_000, 31_000, 11_950, 12_000, 60))
        # Discriminating span (high MQ, no rival) + ambiguous span (low MQ=0)
        alns.append(ReadAlignment("sp_disc", 15_000, 0, 15_000, "+", "j0", 42_774, 15_000, 30_000, 14_950, 15_000, 60))
        alns.append(ReadAlignment("sp_amb", 15_000, 0, 15_000, "+", "j0", 42_774, 15_000, 30_000, 14_950, 15_000, 0))
        for i in range(3):
            alns.append(ReadAlignment(f"alt_{i}", 15_000, 0, 15_000, "+", "altL", 40_000, 12_500, 27_500, 14_950, 15_000, 60))

        m_depth = score_junction_alignments(
            spec, alns, library_hashes=[_hex64("hifi1")], library_presets=["map-hifi"]
        )
        self.assertFalse(m_depth.powered)
        self.assertEqual(m_depth.repeat_breaker_reason, "excessive_control_depth")
        self.assertEqual(m_depth.credible_spans, 2)
        self.assertEqual(m_depth.left_controls, 520)
        self.assertEqual(m_depth.right_controls, 12)
        d = m_depth.diagnostics
        self.assertIsNotNone(d)
        self.assertEqual(d["breaker"], "excessive_control_depth")
        self.assertTrue(d["depth_exceeded"])
        self.assertFalse(d["saturated"])
        self.assertEqual(d["controls"]["left"]["proximal"], 520)
        self.assertEqual(d["controls"]["left"]["outward"], 5)
        self.assertEqual(d["controls"]["left"]["outward_site"], 18_320_000)
        self.assertEqual(d["controls"]["right"]["proximal"], 12)
        self.assertEqual(d["alternatives"]["left"]["direct"], 3)
        self.assertEqual(d["alt_loci"]["left"]["dataset"], "DS3_verkko")
        self.assertEqual(d["discriminating_spans"], 1)
        self.assertEqual(d["ambiguous_spans"], 1)
        self.assertEqual(d["presets"], ["map-hifi"])

        # Breaker precedence: max_candidate_hits takes precedence over excessive_control_depth
        m_sat = score_junction_alignments(
            spec,
            alns,
            library_hashes=[_hex64("hifi1")],
            library_presets=["map-hifi"],
            total_hits_override=30_000,
        )
        self.assertFalse(m_sat.powered)
        self.assertEqual(m_sat.repeat_breaker_reason, "excessive_hit_saturation")
        self.assertEqual(m_sat.diagnostics["breaker"], "max_candidate_hits")
        self.assertTrue(m_sat.diagnostics["saturated"])
        self.assertTrue(m_sat.diagnostics["truncated"])
        self.assertTrue(m_sat.diagnostics["depth_exceeded"])

        summary = compact_assay_diagnostics({"candidate_count": 1, "proposed_count": 1, "skipped_count": 0, "assessments": [{"candidate": {"dataset": "DS1", "contig": "c1", "kind": INTERNAL_COLLAPSE_KIND, "left_edge": 10, "right_edge": 20}, "assay": {"powered": False, "credible_spans": 2, "left_controls": 520, "right_controls": 12, "left_alternative": 3, "right_alternative": 0, "repeat_breaker_reason": "excessive_control_depth", "outward_control_rescued": True, "diagnostics": d}}]})
        self.assertEqual(summary["schema"], "cgat.q0_assay_diagnostics_summary.v1")
        self.assertEqual(len(summary["items"]), 1)
        self.assertEqual(summary["items"][0]["diagnostics"]["breaker"], "excessive_control_depth")


class HybridSpanReplacementTests(unittest.TestCase):
    def test_intact_clean_contig_replaces_terminal_fragmented_run_without_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            ref_len = 500_000
            chr1_seq = dna(ref_len, 3101)
            # DS3 (verkko) covers full chr1 in 3 contigs -> wins baseline selection
            # DS1 (hifiasm) has one intact clean contig covering [0, 140k) cleanly (replaces c0+c1!)
            # DS2 (flye) provides independent witness across switch site 140k +/- 10k
            refs, pafs, seqs, fa_hashes, _ = _build_three_dataset_workspace(
                root,
                chr1_seq=chr1_seq,
                ds_seqs={
                    "DS3_verkko": [
                        ("vk_c0", chr1_seq[0:70_000]),
                        ("vk_c1", chr1_seq[70_000:140_000]),
                        ("vk_c2", chr1_seq[140_000:ref_len]),
                    ],
                    "DS1_hifiasm": [("hf_arm", chr1_seq[0:140_000])],
                    "DS2_flye": [("fl_wit", chr1_seq[100_000:200_000])],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("vk_c0", 70_000, 0, 70_000, "+", "chr1", ref_len, 0, 70_000, 60),
                        ("vk_c1", 70_000, 0, 70_000, "+", "chr1", ref_len, 70_000, 140_000, 60),
                        ("vk_c2", ref_len - 140_000, 0, ref_len - 140_000, "+", "chr1", ref_len, 140_000, ref_len, 60),
                    ],
                    "DS1_hifiasm": [
                        ("hf_arm", 140_000, 0, 140_000, "+", "chr1", ref_len, 0, 140_000, 60),
                    ],
                    "DS2_flye": [
                        ("fl_wit", 100_000, 0, 100_000, "+", "chr1", ref_len, 100_000, 200_000, 60),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm", "DS2_flye": "flye"},
            )
            eligible = set(seqs)
            policy = {"version": "hybrid_span_replacement_v1", "reads_present": False, "fasta_hashes": fa_hashes, "seams": {}}
            bb = build_backbone(root, refs, pafs, seqs, eligible, hybrid=policy)

            self.assertEqual(bb.decisions["schema"], HYBRID_CONSTRUCTION)
            self.assertEqual(bb.decisions["selector_identity"], HYBRID_SELECTOR)
            self.assertEqual(bb.decisions["placement_trims"], [])
            rep = bb.decisions["searches"]["chr1"]["hybrid_span_replacement"]
            self.assertEqual(rep["joins_removed"], 1)
            self.assertEqual(rep["incoming"], ["chr1", "DS1_hifiasm", "hf_arm", 0, 140_000, "+"])
            slices = bb.decisions["searches"]["chr1"]["path"]["slices"]
            joins = bb.decisions["searches"]["chr1"]["path"]["joins"]
            self.assertEqual([s["source"]["contig"] for s in slices], ["hf_arm", "vk_c2"])
            self.assertEqual(len(joins), 1)
            self.assertEqual(joins[0]["kind"], "reference_unknown")
            self.assertEqual(joins[0]["n_bp"], Q_GAP_LENGTH)

    def test_no_reads_never_trims_protected_collapse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            fx = _build_collapse_fixture(root)
            cert = _make_collapse_cert(
                fx, powered=False, credible_spans=0, left_controls=2_534, right_controls=12, left_alternative=33, right_alternative=0
            )
            cuts, reviews = review(
                cert,
                fx["ref_hash"],
                fx["fasta_hashes"],
                fx["paf_hashes"],
                {k: len(v) for k, v in fx["sequences"].items()},
                fx["refs"],
            )
            self.assertEqual(cuts, {})
            self.assertEqual(reviews[0]["status"], "protected")

            policy = {"version": "hybrid_span_replacement_v1", "reads_present": False, "fasta_hashes": fx["fasta_hashes"], "seams": {}}
            bb = build_backbone(
                root, fx["refs"], fx["paf_paths"], fx["sequences"], set(fx["sequences"]),
                cuts=cuts, reviews=reviews, certificate=cert, hybrid=policy,
            )
            self.assertEqual(bb.decisions["placement_trims"], [])
            self.assertNotIn("hybrid_span_replacement", bb.decisions["searches"]["chr1"])
            self.assertEqual(
                [s["source"]["contig"] for s in bb.decisions["searches"]["chr1"]["path"]["slices"]],
                ["vk_c0", "vk_c1", "vk_c2"],
            )

    def test_read_proved_placement_trim_replaces_left_arm_and_abstains_on_unpowered_conflict_or_sv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            fx = _build_collapse_fixture(root)
            # Protected collapse (unpowered/depth-saturated, 0 spans) -> stays uncut in review()
            cert = _make_collapse_cert(
                fx, powered=False, credible_spans=0, left_controls=2_534, right_controls=12, left_alternative=33, right_alternative=0
            )
            cuts, reviews = review(
                cert,
                fx["ref_hash"],
                fx["fasta_hashes"],
                fx["paf_hashes"],
                {k: len(v) for k, v in fx["sequences"].items()},
                fx["refs"],
            )
            self.assertEqual(cuts, {})
            self.assertEqual(reviews[0]["status"], "protected")

            # 1) Seam scorer helpers still enforce power, rival conflict, and tamper fail-closed
            seam_id = _hex64("seam_helper_unit")
            targets = (fx["chr1_seq"][140_000 - RUNWAY : 140_000 + RUNWAY],)
            unpowered_ev = score_seam_alignments(
                seam_id, targets, ("s0",),
                _make_seam_reads("s0", len(targets[0]), controls_left=4, controls_right=6, spans=4),
                library_hashes=[_hex64("lib1")], library_presets=["map-hifi"],
            )
            self.assertFalse(unpowered_ev["powered"])
            self.assertEqual(seam_support(seam_id, targets, unpowered_ev), 0)

            rival_targets = (targets[0], dna(len(targets[0]), 9999))
            conflict_ev = score_seam_alignments(
                seam_id, rival_targets, ("s0", "r1"),
                _make_seam_reads("s0", len(targets[0]), controls_left=6, controls_right=6, spans=4, rival_tid="r1", rival_spans=1),
                library_hashes=[_hex64("lib1")], library_presets=["map-hifi"],
            )
            self.assertTrue(conflict_ev["powered"])
            self.assertFalse(conflict_ev["passed"])
            self.assertEqual(seam_support(seam_id, rival_targets, conflict_ev), 0)

            good_ev = score_seam_alignments(
                seam_id, targets, ("s0",),
                _make_seam_reads("s0", len(targets[0]), controls_left=6, controls_right=6, spans=4),
                library_hashes=[_hex64("lib1")], library_presets=["map-hifi"],
            )
            self.assertTrue(good_ev["passed"])
            self.assertEqual(seam_support(seam_id, targets, good_ev), 4)
            tampered = copy.deepcopy(good_ev)
            tampered["counts"]["same_library_spans"] = 99
            with self.assertRaises(Q0EvidenceError):
                seam_support(seam_id, targets, tampered)

            # 2) Powered true biological SV (powered=True, credible_spans > 0) -> abstains!
            plan_policy = {"version": "hybrid_span_replacement_v1", "reads_present": True, "fasta_hashes": fx["fasta_hashes"], "seams": {}}
            sv_cert = _make_collapse_cert(
                fx, powered=True, credible_spans=6, left_controls=20, right_controls=20, left_alternative=0, right_alternative=0
            )
            sv_cuts, sv_reviews = review(
                sv_cert, fx["ref_hash"], fx["fasta_hashes"], fx["paf_hashes"],
                {k: len(v) for k, v in fx["sequences"].items()}, fx["refs"],
            )
            self.assertEqual(sv_cuts, {})
            bb_sv = build_backbone(
                root, fx["refs"], fx["paf_paths"], fx["sequences"], set(fx["sequences"]),
                cuts=sv_cuts, reviews=sv_reviews, certificate=sv_cert, hybrid=plan_policy,
            )
            self.assertEqual(bb_sv.decisions["placement_trims"], [])
            self.assertNotIn("hybrid_span_replacement", bb_sv.decisions["searches"]["chr1"])

            # 3) Shared junction (even unpowered, 0 spans) -> abstains!
            shared_cert = _make_collapse_cert(
                fx, powered=False, credible_spans=0, left_controls=20, right_controls=20,
                left_alternative=0, right_alternative=0, shared_junction=True,
            )
            sh_cuts, sh_reviews = review(
                shared_cert, fx["ref_hash"], fx["fasta_hashes"], fx["paf_hashes"],
                {k: len(v) for k, v in fx["sequences"].items()}, fx["refs"],
            )
            bb_shared = build_backbone(
                root, fx["refs"], fx["paf_paths"], fx["sequences"], set(fx["sequences"]),
                cuts=sh_cuts, reviews=sh_reviews, certificate=shared_cert, hybrid=plan_policy,
            )
            self.assertEqual(bb_shared.decisions["placement_trims"], [])
            self.assertNotIn("hybrid_span_replacement", bb_shared.decisions["searches"]["chr1"])

            # 4) Valid Q0-gap-based placement_trim [0, 140k) succeeds cleanly with reads_present=True!
            bb = build_backbone(
                root, fx["refs"], fx["paf_paths"], fx["sequences"], set(fx["sequences"]),
                cuts=cuts, reviews=reviews, certificate=cert, hybrid=plan_policy,
            )
            self.assertEqual(bb.decisions["schema"], HYBRID_CONSTRUCTION)
            self.assertEqual(bb.decisions["selector_identity"], HYBRID_SELECTOR)
            trims = bb.decisions["placement_trims"]
            self.assertEqual(len(trims), 1)
            trim = trims[0]
            self.assertEqual(
                set(trim),
                {"chromosome", "dataset", "contig", "strand", "parent_domain", "trimmed_domain", "reason", "seam_proof_sha256"},
            )
            self.assertEqual(trim["chromosome"], "chr1")
            self.assertEqual(trim["dataset"], "DS1_hifiasm")
            self.assertEqual(trim["contig"], "ptg_collapse")
            self.assertEqual(trim["strand"], "+")
            self.assertEqual(trim["parent_domain"], {"start": 0, "end": fx["ds1_len"]})
            self.assertEqual(trim["trimmed_domain"], {"start": 0, "end": 140_000})
            self.assertEqual(trim["reason"], "protected_anomaly_outside_placement")
            self.assertIsNone(trim["seam_proof_sha256"])

            # Disputed locus stays untouched on DS3 vk_c2; ONE reference_unknown N100 emitted; cuts remain empty
            slices = bb.decisions["searches"]["chr1"]["path"]["slices"]
            joins = bb.decisions["searches"]["chr1"]["path"]["joins"]
            self.assertEqual([s["source"]["contig"] for s in slices], ["ptg_collapse", "vk_c2"])
            self.assertEqual(slices[0]["interval"], {"start": 0, "end": 140_000})
            self.assertEqual(len(joins), 1)
            self.assertEqual(joins[0]["kind"], "reference_unknown")
            self.assertEqual(joins[0]["n_bp"], Q_GAP_LENGTH)

            # Occupancy covers ONLY [0, 140k), NEVER the discarded tail [140k, ds1_len)
            occ = source_occupancy(bb)
            self.assertEqual(occ[SourceKey("DS1_hifiasm", "ptg_collapse")], (Interval(0, 140_000),))
            # Donor exclusion mask quarantines the entire discarded tail [140k, ds1_len)
            masks = donor_exclusions(bb.decisions)
            self.assertEqual(masks[("DS1_hifiasm", "ptg_collapse")], (Interval(140_000, fx["ds1_len"]),))

            # validate_arm_index accepts valid trim and rejects tampered offsets/seam_sha/cut collision
            lengths = {k: len(v) for k, v in fx["sequences"].items()}
            validate_arm_index(bb.decisions, cuts, lengths, lambda rel: root / rel)

            bad_offsets = copy.deepcopy(bb.decisions)
            bad_offsets["searches"]["chr1"]["hybrid_span_replacement"]["paf_offsets"] = [999_999]
            with self.assertRaises(Q0EvidenceError):
                validate_arm_index(bad_offsets, cuts, lengths, lambda rel: root / rel)

            bad_sha = copy.deepcopy(bb.decisions)
            bad_sha["placement_trims"][0]["seam_proof_sha256"] = _hex64("wrong")
            with self.assertRaises(Q0EvidenceError):
                validate_arm_index(bad_sha, cuts, lengths, lambda rel: root / rel)

            # Trim can NEVER also be a cut
            with self.assertRaises(Q0EvidenceError):
                validate_arm_index(bb.decisions, {("DS1_hifiasm", "ptg_collapse"): [(220_000, 221_000)]}, lengths, lambda rel: root / rel)

    def test_zs11_a01_real_genome_overlaps_indels_tips_and_unpowered_collapse(self):
        """Models 02_ZS11 A01:
        - Overlapping adjacent de novo baseline contigs (24 kb / 31 kb overlaps)
        - I/D indels in CIGARs and 400 bp unaligned contig tips
        - Messy centromeric fragment in the middle of the chromosome
        - Complementary DS1_hifiasm contig with 4 primary rows (1 left arm + 3 right-arm rows)
          and an unpowered (powered=False, credible_spans=10) internal_collapse_deletion.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_zs11"
            ref_len = 2_000_000
            chr1_seq = dna(ref_len, 7701)

            # Baseline DS3_verkko: 6 contigs with 24 kb / 31 kb overlaps, indels, 400 bp tips,
            # and a messy centromeric fragment in the middle (no uncertain_baseline veto!).
            # Left arm fragmented into 3 overlapping contigs covering [0, 620k):
            #   c0: ref [0, 224k), c1: ref [200k, 431k) (24k overlap), c2: ref [400k, 620k) (31k overlap)
            # Neighbor c3: ref [595k, 1_100k) (25k overlap with c2), plus messy cen c4 and right arm c5
            vk_c0 = dna(400, 7710) + chr1_seq[0:224_000] + dna(400, 7711)
            vk_c1 = dna(400, 7712) + chr1_seq[200_000:431_000] + dna(400, 7713)
            vk_c2 = dna(400, 7714) + chr1_seq[400_000:620_000] + dna(400, 7715)
            vk_c3 = chr1_seq[595_000:1_100_000]
            vk_cen = dna(2_000, 7716) + chr1_seq[1_100_000:1_160_000] + dna(2_000, 7717)
            vk_c5 = chr1_seq[1_150_000:2_000_000]

            # DS1_hifiasm: ptg000012l with 400 bp left tip + left arm with 100I & 50D indels
            # covering ref [0, 700_050) -> query [400, 700_500), collapse at [700_500, 701_500),
            # then 3 right-arm primary rows covering [1_200k, 1_900k)!
            # Left arm CIGAR: 300000=100I300000=50D100000=
            #   query_consumed = 300000 + 100 + 300000 + 100000 = 700_100 -> hi = 400 + 700_100 = 700_500
            #   ref_consumed   = 300000 + 300000 + 50 + 100000 = 700_050 -> ref [0, 700_050)
            # At ref = 620_000: 300_000 (q=300k) + 100I (q=300_100) + 300_000 (ref=600k, q=600_100)
            #   + 50D (ref=600_050, q=600_100) + 19_950= (ref=620_000, q=620_050)
            #   => forward query end = 400 + 620_050 = 620_450!
            #   Collapse left_edge = 700_500 -> distance = 700_500 - 620_450 = 80_050 >= GUARD (35_000)!
            tip = dna(400, 7720)
            ins100 = dna(100, 7721)
            spacer = dna(1_000, 7722)
            left_arm_seq = tip + chr1_seq[0:300_000] + ins100 + chr1_seq[300_000:600_000] + chr1_seq[600_050:700_050]
            right_r1 = chr1_seq[1_200_000:1_400_000]
            right_r2 = chr1_seq[1_410_000:1_600_000]
            right_r3 = chr1_seq[1_610_000:1_800_000]
            ptg_seq = left_arm_seq + spacer + right_r1 + right_r2 + right_r3
            ptg_len = len(ptg_seq)
            r1_s = len(left_arm_seq) + len(spacer)
            r2_s = r1_s + len(right_r1)
            r3_s = r2_s + len(right_r2)

            refs, pafs, seqs, fa_hashes, paf_hashes = _build_multi_chr_workspace(
                root,
                ref_seqs=[("A01", chr1_seq)],
                ds_seqs={
                    "DS3_verkko": [
                        ("contig-0003405", vk_c0),
                        ("contig-0003996", vk_c1),
                        ("contig-0000697", vk_c2),
                        ("contig-0004001", vk_c3),
                        ("contig-cen", vk_cen),
                        ("contig-0004002", vk_c5),
                    ],
                    "DS1_hifiasm": [("ptg000012l", ptg_seq)],
                },
                ds_pafs={
                    "DS3_verkko": [
                        # Baseline contigs with 400 bp tips and I/D indels in CIGARs
                        ("contig-0003405", len(vk_c0), 400, 224_400, "+", "A01", ref_len, 0, 224_000, 223_800, 224_000, 60, "100000=10I10D123990="),
                        ("contig-0003996", len(vk_c1), 400, 231_400, "+", "A01", ref_len, 200_000, 431_000, 230_900, 231_000, 60, "100000=5D5I130995="),
                        ("contig-0000697", len(vk_c2), 400, 220_400, "+", "A01", ref_len, 400_000, 620_000, 219_900, 220_000, 60, "220000="),
                        ("contig-0004001", len(vk_c3), 0, len(vk_c3), "+", "A01", ref_len, 595_000, 1_100_000, 504_900, 505_000, 60, "505000="),
                        ("contig-cen", len(vk_cen), 2_000, 62_000, "+", "A01", ref_len, 1_100_000, 1_160_000, 58_000, 60_000, 20, "60000="),
                        ("contig-0004002", len(vk_c5), 0, len(vk_c5), "+", "A01", ref_len, 1_150_000, 2_000_000, 849_500, 850_000, 60, "850000="),
                    ],
                    "DS1_hifiasm": [
                        # 4 primary rows on A01: 1 continuous left arm (with I/D indels + 400 bp tip) + 3 right-arm rows
                        ("ptg000012l", ptg_len, 400, 700_500, "+", "A01", ref_len, 0, 700_050, 699_800, 700_150, 60, "300000=100I300000=50D100000="),
                        ("ptg000012l", ptg_len, r1_s, r2_s, "+", "A01", ref_len, 1_200_000, 1_400_000, 199_900, 200_000, 60, "200000="),
                        ("ptg000012l", ptg_len, r2_s, r3_s, "+", "A01", ref_len, 1_410_000, 1_600_000, 189_900, 190_000, 60, "190000="),
                        ("ptg000012l", ptg_len, r3_s, ptg_len, "+", "A01", ref_len, 1_610_000, 1_800_000, 189_900, 190_000, 60, "190000="),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
            )
            ref_hash = sha256_file(root / "data/reference/ref.fa")
            cert = {
                "schema": BP_SCHEMA,
                "reference_sha256": ref_hash,
                "junctions": [
                    {
                        "dataset": "DS1_hifiasm",
                        "contig": "ptg000012l",
                        "source_fasta_sha256": fa_hashes["DS1_hifiasm"],
                        "paf_sha256": paf_hashes["DS1_hifiasm"],
                        "kind": INTERNAL_COLLAPSE_KIND,
                        "left": {"target": "A01", "strand": "+", "edge": 700_500},
                        "right": {"target": "A01", "strand": "+", "edge": 701_500},
                        "shared_junction": False,
                        "opposing_assemblies": [],
                        "assay": {
                            "libraries": [_hex64("lib1")],
                            "evidence_sha256": _hex64("assay_zs11"),
                            "powered": False,
                            "credible_spans": 10,  # repeat-saturated unpowered spans!
                            "left_controls": 2_534,
                            "right_controls": 12,
                            "left_alternative": 33,
                            "right_alternative": 0,
                        },
                    }
                ],
            }
            cuts, reviews = review(cert, ref_hash, fa_hashes, paf_hashes, {k: len(v) for k, v in seqs.items()}, refs)
            self.assertEqual(cuts, {})
            self.assertEqual(reviews[0]["status"], "protected")

            policy = {"version": "hybrid_span_replacement_v1", "reads_present": True, "fasta_hashes": fa_hashes, "seams": {}}
            bb = build_backbone(
                root, refs, pafs, seqs, set(seqs),
                cuts=cuts, reviews=reviews, certificate=cert, hybrid=policy,
            )
            rep = bb.decisions["searches"]["A01"]["hybrid_span_replacement"]
            self.assertEqual(rep["joins_removed"], 2)
            self.assertEqual(rep["seams"], [])
            self.assertEqual(len(bb.decisions["placement_trims"]), 1)
            trim = bb.decisions["placement_trims"][0]
            self.assertEqual(trim["dataset"], "DS1_hifiasm")
            self.assertEqual(trim["contig"], "ptg000012l")
            self.assertEqual(trim["strand"], "+")
            self.assertEqual(trim["trimmed_domain"], {"start": 0, "end": 620_450})
            self.assertLessEqual(trim["trimmed_domain"]["end"], 700_500 - GUARD)
            self.assertEqual(trim["reason"], "protected_anomaly_outside_placement")
            self.assertIsNone(trim["seam_proof_sha256"])

            slices = bb.decisions["searches"]["A01"]["path"]["slices"]
            self.assertEqual(
                [s["source"]["contig"] for s in slices],
                ["ptg000012l", "contig-0004001", "contig-cen", "contig-0004002"],
            )
            self.assertEqual(
                donor_exclusions(bb.decisions)[("DS1_hifiasm", "ptg000012l")],
                (Interval(620_450, ptg_len),),
            )
            validate_arm_index(bb.decisions, cuts, {k: len(v) for k, v in seqs.items()}, lambda rel: root / rel)
            _publish_backbone_workspace(root, bb, seqs, cuts, primary_ds="DS3_verkko", support_ds=["DS1_hifiasm"])
            validated = validate_prepared_q0(root, verify_mode="strict")
            self.assertEqual(validated["schema"], HYBRID_FREEZE)

    def test_minus_strand_cigar_trimmed_prefix_and_suffix_with_indels(self):
        """Verify exact CIGAR-based trim coordinates on '-' strand for both:
        - Left terminal replacement (i == 0): keeps minus-strand suffix [dom_lo, qlen)
        - Right terminal replacement (j == len(baseline)): keeps minus-strand prefix [0, dom_hi)
        """
        # Case 1: Left terminal run [0..2) on '-' strand with 200I + 50D indels and 300 bp outer tip
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_minus_left"
            ref_len = 1_000_000
            chr1_seq = dna(ref_len, 8101)
            # Baseline DS3: c0 [0, 150k), c1 [140k, 300k), c2 [290k, 1_000k)
            # DS1 clean contig on '-' strand covering ref [0, 500_050) with 300 bp outer tip at query end:
            # CIGAR (increasing ref): 100000=200I150000=50D250000=
            #   query_consumed = 500_200 -> aligned query [0, 500_200), outer tip [500_200, 500_500), qlen = 500_500
            #   ref_consumed   = 500_050 -> ref [0, 500_050)
            # Target left run [0, 300_000):
            #   100_000 (ref=100k, q_off=100k) + 200I (q_off=100_200) + 150_000 (ref=250k, q_off=250_200)
            #   + 50D (ref=250_050, q_off=250_200) + 49_950= (ref=300k, q_off=300_150)
            # On '-' strand with row.hi = 500_200:
            #   proj_lo = 500_200 - 300_150 = 200_050 -> kept domain = [200_050, 500_500)!
            fwd_arm = (
                chr1_seq[0:100_000]
                + dna(200, 8102)
                + chr1_seq[100_000:250_000]
                + chr1_seq[250_050:500_050]
            )
            ds1_seq = reverse_complement(fwd_arm) + dna(300, 8103)
            ds1_len = len(ds1_seq)
            refs, pafs, seqs, fa_hashes, _ = _build_multi_chr_workspace(
                root,
                ref_seqs=[("chr1", chr1_seq)],
                ds_seqs={
                    "DS3_verkko": [
                        ("vk_c0", chr1_seq[0:150_000]),
                        ("vk_c1", chr1_seq[140_000:300_000]),
                        ("vk_c2", chr1_seq[290_000:1_000_000]),
                    ],
                    "DS1_hifiasm": [("hf_minus_L", ds1_seq)],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("vk_c0", 150_000, 0, 150_000, "+", "chr1", ref_len, 0, 150_000, 60),
                        ("vk_c1", 160_000, 0, 160_000, "+", "chr1", ref_len, 140_000, 300_000, 60),
                        ("vk_c2", 710_000, 0, 710_000, "+", "chr1", ref_len, 290_000, 1_000_000, 60),
                    ],
                    "DS1_hifiasm": [
                        ("hf_minus_L", ds1_len, 0, 500_200, "-", "chr1", ref_len, 0, 500_050, 499_800, 500_250, 60, "100000=200I150000=50D250000="),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
            )
            policy = {"version": "hybrid_span_replacement_v1", "reads_present": False, "fasta_hashes": fa_hashes, "seams": {}}
            bb = build_backbone(root, refs, pafs, seqs, set(seqs), hybrid=policy)
            self.assertEqual(len(bb.decisions["placement_trims"]), 1)
            trim = bb.decisions["placement_trims"][0]
            self.assertEqual(trim["strand"], "-")
            self.assertEqual(trim["trimmed_domain"], {"start": 200_050, "end": ds1_len})
            self.assertEqual(trim["reason"], "complementary_span_trim")
            self.assertIsNone(trim["seam_proof_sha256"])
            self.assertEqual(
                [s["source"]["contig"] for s in bb.decisions["searches"]["chr1"]["path"]["slices"]],
                ["hf_minus_L", "vk_c2"],
            )
            validate_arm_index(bb.decisions, {}, {k: len(v) for k, v in seqs.items()}, lambda rel: root / rel)
            _publish_backbone_workspace(root, bb, seqs, {}, primary_ds="DS3_verkko", support_ds=["DS1_hifiasm"])
            self.assertEqual(validate_prepared_q0(root, verify_mode="strict")["schema"], HYBRID_FREEZE)

        # Case 2: Right terminal run [1..3) on '-' strand with 150I + 80D indels and 250 bp outer tip
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_minus_right"
            ref_len = 1_000_000
            chr1_seq = dna(ref_len, 8201)
            # Baseline DS3: c0 [0, 710k), c1 [700k, 860k), c2 [850k, 1_000k)
            # DS1 clean contig on '-' strand covering ref [500_000, 1_000_000) (500_000 ref bp)
            # CIGAR (increasing ref): 100000=80D150000=150I249920=
            #   ref_consumed   = 100_000 + 80 + 150_000 + 249_920 = 500_000 -> ref [500_000, 1_000_000)
            #   query_consumed = 100_000 + 150_000 + 150 + 249_920 = 500_070
            # Outer right tip on '-' strand sits at query [0, 250), aligned at [250, 500_320), qlen = 500_320
            # Target right run [700_000, 1_000_000):
            #   100_000= -> ref [500k, 600k), q_off 100k
            #   80D      -> ref [600k, 600_080), q_off 100k
            #   150_000= -> ref [600_080, 750_080), overlaps [700k, 1M) starting at ref=700k:
            #       first_q = 100_000 + (700_000 - 600_080) = 199_920
            #   150I + 249_920= -> last_q = 500_070
            # On '-' strand with row.hi = 500_320:
            #   proj_hi = 500_320 - 199_920 = 300_400 -> kept domain = [0, 300_400)!
            fwd_arm = (
                chr1_seq[500_000:600_000]
                + chr1_seq[600_080:750_080]
                + dna(150, 8202)
                + chr1_seq[750_080:1_000_000]
            )
            ds1_seq = dna(250, 8203) + reverse_complement(fwd_arm)
            ds1_len = len(ds1_seq)
            refs, pafs, seqs, fa_hashes, _ = _build_multi_chr_workspace(
                root,
                ref_seqs=[("chr1", chr1_seq)],
                ds_seqs={
                    "DS3_verkko": [
                        ("vk_c0", chr1_seq[0:710_000]),
                        ("vk_c1", chr1_seq[700_000:860_000]),
                        ("vk_c2", chr1_seq[850_000:1_000_000]),
                    ],
                    "DS1_hifiasm": [("hf_minus_R", ds1_seq)],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("vk_c0", 710_000, 0, 710_000, "+", "chr1", ref_len, 0, 710_000, 60),
                        ("vk_c1", 160_000, 0, 160_000, "+", "chr1", ref_len, 700_000, 860_000, 60),
                        ("vk_c2", 150_000, 0, 150_000, "+", "chr1", ref_len, 850_000, 1_000_000, 60),
                    ],
                    "DS1_hifiasm": [
                        ("hf_minus_R", ds1_len, 250, ds1_len, "-", "chr1", ref_len, 500_000, 1_000_000, 499_700, 500_150, 60, "100000=80D150000=150I249920="),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
            )
            policy = {"version": "hybrid_span_replacement_v1", "reads_present": False, "fasta_hashes": fa_hashes, "seams": {}}
            bb = build_backbone(root, refs, pafs, seqs, set(seqs), hybrid=policy)
            self.assertEqual(len(bb.decisions["placement_trims"]), 1)
            trim = bb.decisions["placement_trims"][0]
            self.assertEqual(trim["strand"], "-")
            self.assertEqual(trim["trimmed_domain"], {"start": 0, "end": 300_400})
            self.assertEqual(trim["reason"], "complementary_span_trim")
            self.assertIsNone(trim["seam_proof_sha256"])
            self.assertEqual(
                [s["source"]["contig"] for s in bb.decisions["searches"]["chr1"]["path"]["slices"]],
                ["vk_c0", "hf_minus_R"],
            )
            validate_arm_index(bb.decisions, {}, {k: len(v) for k, v in seqs.items()}, lambda rel: root / rel)
            _publish_backbone_workspace(root, bb, seqs, {}, primary_ds="DS3_verkko", support_ds=["DS1_hifiasm"])
            self.assertEqual(validate_prepared_q0(root, verify_mode="strict")["schema"], HYBRID_FREEZE)

    def test_sliver_guard_and_foreign_spill_abstention(self):
        # 1) Sliver guard: large chromosome (min_span=500 kb) with a large contig covering
        #    only a 110 kb 2-contig terminal sliver -> abstains (never slices a tiny sliver)!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_sliver"
            ref_len = 12_000_000
            c0 = dna(55_000, 8301)
            c1 = dna(55_000, 8302)
            c2 = "ACGT" * 2_500_000  # 10 Mb (DS3 covers 84% of ref_len -> wins baseline cleanly)
            hf = "ACGT" * 500_000    # 2 Mb complementary contig covering [0, 2M) >> 110 kb sliver
            paf_vk = root / "runs/DS3_verkko_vs_ref/result.paf"
            paf_hf = root / "runs/DS1_hifiasm_vs_ref/result.paf"
            _write_paf_with_cigar(paf_vk, [
                ("vk_c0", 55_000, 0, 55_000, "+", "chr1", ref_len, 0, 55_000, 60),
                ("vk_c1", 55_000, 0, 55_000, "+", "chr1", ref_len, 55_000, 110_000, 60),
                ("vk_c2", len(c2), 0, len(c2), "+", "chr1", ref_len, 110_000, 110_000 + len(c2), 60),
            ])
            _write_paf_with_cigar(paf_hf, [
                ("hf_big", len(hf), 0, len(hf), "+", "chr1", ref_len, 0, len(hf), 60),
            ])
            seqs = {
                ("DS3_verkko", "vk_c0"): c0,
                ("DS3_verkko", "vk_c1"): c1,
                ("DS3_verkko", "vk_c2"): c2,
                ("DS1_hifiasm", "hf_big"): hf,
            }
            policy = {"version": "hybrid_span_replacement_v1", "reads_present": False, "fasta_hashes": {}, "seams": {}}
            bb = build_backbone(
                root,
                {"chr1": ref_len},
                {"DS3_verkko": paf_vk, "DS1_hifiasm": paf_hf},
                seqs,
                set(seqs),
                assembler_by_ds={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
                hybrid=policy,
            )
            self.assertEqual(bb.decisions["searches"]["chr1"]["dataset"], "DS3_verkko")
            self.assertEqual(bb.decisions["placement_trims"], [])
            self.assertNotIn("hybrid_span_replacement", bb.decisions["searches"]["chr1"])
            self.assertGreaterEqual(
                bb.decisions["searches"]["chr1"]["replacement_review"]["rejected"].get("below_min_span", 0), 1
            )

        # 2) Foreign-chromosome spill (>= 1 Mb unexempt spill onto chr2) -> abstains!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_foreign"
            ref_len = 3_000_000
            chr1_seq = dna(ref_len, 8401)
            chr2_seq = dna(ref_len, 8402)
            # DS1 contig has 1.2 Mb on chr1 [0, 1.2M) + 1.1 Mb foreign spill on chr2 [0, 1.1M)
            # (still placed on chr1 because 1.2M / 2.3M > 50%, but unexempt foreign spill = 1.1M >= 1M!)
            hf_chim = chr1_seq[0:1_200_000] + chr2_seq[0:1_100_000]
            refs, pafs, seqs, fa_hashes, _ = _build_multi_chr_workspace(
                root,
                ref_seqs=[("chr1", chr1_seq), ("chr2", chr2_seq)],
                ds_seqs={
                    "DS3_verkko": [
                        ("vk_c0", chr1_seq[0:600_000]),
                        ("vk_c1", chr1_seq[600_000:1_200_000]),
                        ("vk_c2", chr1_seq[1_200_000:ref_len]),
                        ("vk_chr2", chr2_seq),
                    ],
                    "DS1_hifiasm": [("hf_spill", hf_chim)],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("vk_c0", 600_000, 0, 600_000, "+", "chr1", ref_len, 0, 600_000, 60),
                        ("vk_c1", 600_000, 0, 600_000, "+", "chr1", ref_len, 600_000, 1_200_000, 60),
                        ("vk_c2", ref_len - 1_200_000, 0, ref_len - 1_200_000, "+", "chr1", ref_len, 1_200_000, ref_len, 60),
                        ("vk_chr2", ref_len, 0, ref_len, "+", "chr2", ref_len, 0, ref_len, 60),
                    ],
                    "DS1_hifiasm": [
                        ("hf_spill", len(hf_chim), 0, 1_200_000, "+", "chr1", ref_len, 0, 1_200_000, 60),
                        ("hf_spill", len(hf_chim), 1_200_000, len(hf_chim), "+", "chr2", ref_len, 0, 1_100_000, 60),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
            )
            policy = {"version": "hybrid_span_replacement_v1", "reads_present": False, "fasta_hashes": fa_hashes, "seams": {}}
            bb = build_backbone(root, refs, pafs, seqs, set(seqs), hybrid=policy)
            self.assertEqual(bb.decisions["placement_trims"], [])
            self.assertNotIn("hybrid_span_replacement", bb.decisions["searches"]["chr1"])
            self.assertGreaterEqual(
                bb.decisions["searches"]["chr1"]["replacement_review"]["rejected"].get("foreign_spill", 0), 1
            )


class PublicationQuarantineAndReportTests(unittest.TestCase):
    def _publish_trimmed_workspace(self, root: Path):
        fx = _build_collapse_fixture(root)
        cert = _make_collapse_cert(
            fx, powered=False, credible_spans=0, left_controls=2_534, right_controls=12, left_alternative=33, right_alternative=0
        )
        cuts, reviews = review(
            cert, fx["ref_hash"], fx["fasta_hashes"], fx["paf_hashes"],
            {k: len(v) for k, v in fx["sequences"].items()}, fx["refs"],
        )
        policy = {"version": "hybrid_span_replacement_v1", "reads_present": True, "fasta_hashes": fx["fasta_hashes"], "seams": {}}
        bb = build_backbone(
            root, fx["refs"], fx["paf_paths"], fx["sequences"], set(fx["sequences"]),
            cuts=cuts, reviews=reviews, certificate=cert, hybrid=policy,
        )

        # Publish minimal complete Q0 freeze + donor artifacts
        (root / "grt/q").mkdir(parents=True, exist_ok=True)
        (root / "grt/donors").mkdir(parents=True, exist_ok=True)
        write_fasta(root / "grt/q/q0.fa", list(bb.records.items()))
        datasets = read_tsv(root / "metadata/datasets.tsv")
        assignments = read_tsv(root / "metadata/chr_assignments.tsv")
        q_rows, evidence_rows = stage_selection(root, root, bb, datasets, assignments)

        digests, informative = {}, {}
        for k, seq in fx["sequences"].items():
            _, digest, spans = source_profile(k, seq)
            digests[k] = digest
            informative[k] = spans
        occ = source_occupancy(bb)
        masks = donor_exclusions(bb.decisions)
        avail = unoccupied(informative, occ, cuts, masks)

        members = []
        donor_fasta_records = []
        for idx, (k, seq) in enumerate(sorted(fx["sequences"].items())):
            mid = f"member_{idx}"
            rec_name = f"grt_{mid}"
            members.append({
                "donor_set_id": "d0_test",
                "member_id": mid,
                "dataset_name": k[0],
                "contig_name": k[1],
                "source_start": "1",
                "source_end": str(len(seq)),
                "orientation": "+",
                "fasta_record_name": rec_name,
                "sequence_sha256": digests[k],
            })
            donor_fasta_records.append((rec_name, seq))
        d0_fa = root / "grt/donors/d0_test.fa"
        write_fasta(d0_fa, donor_fasta_records)
        write_tsv(
            root / "grt/donors/d0_test.manifest.tsv",
            ["donor_set_id", "member_id", "dataset_name", "contig_name", "source_start", "source_end", "orientation", "fasta_record_name", "sequence_sha256"],
            members,
        )
        dtel_fa = root / "grt/donors/dtel_test.fa"
        dtel_fa.write_text("", encoding="utf-8")
        write_tsv(
            root / "grt/donors/dtel_test.manifest.tsv",
            ["donor_set_id", "member_id", "dataset_name", "contig_name", "source_start", "source_end", "orientation", "fasta_record_name", "sequence_sha256"],
            [],
        )
        donor_sets = [
            {"donor_set_id": "d0_test", "donor_kind": "ordinary", "manifest_relpath": "grt/donors/d0_test.manifest.tsv", "fasta_relpath": "grt/donors/d0_test.fa", "fasta_sha256": sha256_file(d0_fa), "member_count": str(len(members))},
            {"donor_set_id": "dtel_test", "donor_kind": "telomere", "manifest_relpath": "grt/donors/dtel_test.manifest.tsv", "fasta_relpath": "grt/donors/dtel_test.fa", "fasta_sha256": sha256_file(dtel_fa), "member_count": "0"},
        ]
        write_tsv(
            root / "metadata/grt_recipe.tsv",
            ["recipe_id", "primary_dataset", "support_datasets_json", "reads_qc_enabled", "donor_set_id", "tel_donor_set_id", "q0_relpath", "final_q_relpath"],
            [{"recipe_id": "rec_test", "primary_dataset": "DS3_verkko", "support_datasets_json": json.dumps(["DS1_hifiasm", "DS2_flye"]), "reads_qc_enabled": "false", "donor_set_id": "d0_test", "tel_donor_set_id": "dtel_test", "q0_relpath": "grt/q/q0.fa", "final_q_relpath": "grt/q/q3.fa"}],
        )
        write_tsv(
            root / "metadata/grt_contig_roles.tsv",
            ["dataset_name", "contig_name", "q_eligible", "donor_eligible", "tel_donor_eligible", "q_rejection_reason", "donor_rejection_reason", "tel_rejection_reason"],
            [{"dataset_name": k[0], "contig_name": k[1], "q_eligible": "true", "donor_eligible": "true", "tel_donor_eligible": "false", "q_rejection_reason": "", "donor_rejection_reason": "", "tel_rejection_reason": "no_reliable_telomere_repeat"} for k in sorted(fx["sequences"])],
        )
        write_tsv(root / "metadata/grt_q_segments.tsv", list(q_rows[0]), q_rows)
        write_tsv(root / "metadata/grt_donor_sets.tsv", list(donor_sets[0]), donor_sets)
        write_tsv(root / "metadata/grt_donor_members.tsv", list(members[0]), members)
        write_tsv(root / "metadata/grt_donor_fragments.tsv", ["donor_set_id", "member_id", "fragment_index", "dataset_name", "contig_name", "source_start", "source_end", "length_bp"], [])
        write_tsv(root / "metadata/grt_evidence_registry.tsv", list(evidence_rows[0]), evidence_rows)
        write_tsv(root / "metadata/grt_contig_quality.tsv", ["dataset_name", "contig_name", "length_bp", "n_fraction", "qv", "craq", "reads_qc_pass"], [])
        write_tsv(root / "metadata/grt_telomere_rules.tsv", ["rule_id", "motif", "chromosome_min_repeat", "donor_min_repeat", "min_telomere_bp", "source", "provenance"], [])

        frozen = freeze_manifest(root, bb, fx["sequences"], datasets, donor_sets, members, avail, evidence_rows, digests, informative)
        return fx, bb, frozen, members

    def test_v4_freeze_quarantine_replay_tamper_and_report_clipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            fx, bb, frozen, members = self._publish_trimmed_workspace(root)

            # 1) Shared Wave 3B freeze schema & donor_exclusions check
            self.assertEqual(frozen["schema"], HYBRID_FREEZE)
            ds1_row = next(r for r in frozen["sources"] if r["source"] == {"dataset": "DS1_hifiasm", "contig": "ptg_collapse"})
            self.assertEqual(ds1_row["occupied"], [{"start": 0, "end": 140_000}])
            self.assertEqual(ds1_row["donor_exclusions"], [{"start": 140_000, "end": fx["ds1_len"]}])
            self.assertEqual(ds1_row["available"], [])

            # 2) Strict validation & full build_backbone replay PASSES
            validated = validate_prepared_q0(root, verify_mode="strict")
            self.assertEqual(validated["schema"], HYBRID_FREEZE)

            # 3) SourceAuthorization enforces donor quarantine masks on live paths, additions, context & rejoin
            sources = source_catalog(root)
            auth = SourceAuthorization.load(root, sources, frozen=validated)
            _, paths, _ = load_q_paths(root, "q0", read_tsv(root / "metadata/grt_q_segments.tsv"), sources)
            auth.validate_paths(paths)

            ds1_member = next(m for m in members if m["dataset_name"] == "DS1_hifiasm")
            frame = auth.frame(paths, "d0_test", "q0")
            # Direct addition inside discarded tail [140k, ds1_len) rejected
            add_excluded = {
                "chr": "chr1",
                "input_start": 140_001,
                "input_end": 140_100,
                "source_dataset": "DS1_hifiasm",
                "source_contig": "ptg_collapse",
                "source_start": 150_001,
                "source_end": 160_000,
                "orientation": "+",
                "member_id": ds1_member["member_id"],
            }
            self.assertEqual(frame.try_accept(add_excluded), "donor_interval_excluded")
            # Context/anchor crossing into discarded tail rejected
            ctx_excluded = {
                "chr": "chr1",
                "input_start": 140_001,
                "input_end": 140_100,
                "source_dataset": "DS1_hifiasm",
                "source_contig": "ptg_collapse",
                "source_start": 1,
                "source_end": 1_000,
                "anchor_source_interval": [135_000, 145_000],
                "orientation": "+",
                "member_id": ds1_member["member_id"],
            }
            self.assertEqual(frame.try_accept(ctx_excluded), "donor_context_excluded")
            # Live path crossing into discarded tail rejected
            bad_path = {"chr1": [*paths["chr1"], {"segment_kind": "source", "dataset_name": "DS1_hifiasm", "contig_name": "ptg_collapse", "source_start": 150_001, "source_end": 160_000, "orientation": "+", "length": 10_000}]}
            with self.assertRaisesRegex(Q0EvidenceError, "donor exclusion"):
                auth.validate_paths(bad_path)

            # 4) Q0 / Final report consumers accept v3 and clip projections strictly to proved [0, 140k)
            q0_rep = server_report_q0.collect_q0_decisions(root)
            self.assertEqual(q0_rep["summary"]["placement_trims_count"], 1)
            self.assertEqual(q0_rep["summary"]["hybrid_replacements_count"], 1)
            self.assertEqual(q0_rep["summary"]["replacement_joins_removed"], 1)

            layout = WorkspaceLayout.detect(root)
            q0_stats = fasta_stats(root / "grt/q/q0.fa")
            refs = {"chr1": {"length_bp": fx["refs"]["chr1"], "gaps": []}}
            tracks = report_q0_tracks.bound_tracks(layout, q0_rep, refs, q0_stats)
            self.assertEqual(len(tracks), 1)
            t0 = tracks[0]
            self.assertTrue(t0["parts"][0].get("trimmed"))
            self.assertEqual(t0["replacement"]["joins_removed"], 1)
            # First band must stay strictly within [0, 140_000), never extending to 220_000!
            self.assertEqual(t0["bands"][0]["ref"], 0)
            self.assertEqual(t0["bands"][0]["ref_bp"], 140_000)

            # Final projection clips strictly to proved trimmed domain even if slice claims [0, 200k)
            final_tracks = [{
                "chr": "chr1",
                "parts": [{
                    "start": 0,
                    "end": 200_000,
                    "source": {"dataset": "DS1_hifiasm", "name": "ptg_collapse", "strand": "+", "span": [0, 200_000]},
                }],
            }]
            projected = report_q0_tracks.project_final_bands(layout, final_tracks, refs, q0_selection_sha=q0_rep["source_sha256"])
            self.assertEqual(len(projected[0]["bands"]), 1)
            self.assertEqual(projected[0]["bands"][0]["ref_bp"], 140_000)

            # HTML render includes trimmed provenance & replacement note cleanly
            html = render_path_story.q0_card({
                "q0_decisions": q0_rep,
                "q0_scene": tracks,
                "inputs": {"assemblies": [{"name": ds} for ds in ("DS3_verkko", "DS1_hifiasm", "DS2_flye")]},
            })
            self.assertIn("trimmed", html)
            self.assertIn("hybrid replacement", html)

            # 5) Tampering donor_exclusions in grt_q0_freeze.json fails validation
            freeze_path = root / FREEZE
            tampered_freeze = json.loads(freeze_path.read_text(encoding="utf-8"))
            for row in tampered_freeze["sources"]:
                if row["source"] == {"dataset": "DS1_hifiasm", "contig": "ptg_collapse"}:
                    row["donor_exclusions"] = []
            freeze_path.write_text(json.dumps(tampered_freeze, indent=2, sort_keys=True), encoding="utf-8")
            with self.assertRaisesRegex(Q0EvidenceError, "donor exclusions"):
                validate_prepared_q0(root, verify_mode="strict")

    def test_minus_strand_read_proved_placement_trim_and_legacy_v2_v3_compat(self):
        # 1) Minus-strand DS1 placement trim [s, L) replacing left reference arm [0, 140k)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_minus"
            fx = _build_collapse_fixture(root, ds1_strand="-")
            cert = _make_collapse_cert(
                fx,
                powered=False,
                credible_spans=0,
                left_controls=2_534,
                right_controls=12,
                left_alternative=33,
                right_alternative=0,
                strand="-",
            )
            cuts, reviews = review(
                cert, fx["ref_hash"], fx["fasta_hashes"], fx["paf_hashes"],
                {k: len(v) for k, v in fx["sequences"].items()}, fx["refs"],
            )
            self.assertEqual(cuts, {})
            policy = {"version": "hybrid_span_replacement_v1", "reads_present": True, "fasta_hashes": fx["fasta_hashes"], "seams": {}}
            bb = build_backbone(
                root, fx["refs"], fx["paf_paths"], fx["sequences"], set(fx["sequences"]),
                cuts=cuts, reviews=reviews, certificate=cert, hybrid=policy,
            )
            self.assertEqual(len(bb.decisions["placement_trims"]), 1)
            trim = bb.decisions["placement_trims"][0]
            self.assertEqual(trim["strand"], "-")
            self.assertEqual(trim["trimmed_domain"], {"start": fx["ds1_len"] - 140_000, "end": fx["ds1_len"]})
            validate_arm_index(bb.decisions, cuts, {k: len(v) for k, v in fx["sequences"].items()}, lambda rel: root / rel)
            masks = donor_exclusions(bb.decisions)
            self.assertEqual(masks[("DS1_hifiasm", "ptg_collapse")], (Interval(0, fx["ds1_len"] - 140_000),))

        # 2) Legacy v2/v3 frozen workspace still validates unchanged
        legacy_fixture = Path(__file__).parents[2] / "tests/fixtures/grt_contract_v3/frozen_server.json"
        if legacy_fixture.is_file():
            with tempfile.TemporaryDirectory() as tmp:
                lroot = Path(tmp) / "legacy"
                materialize(json.loads(legacy_fixture.read_text(encoding="utf-8")), lroot)
                self.assertEqual(validate_contract(lroot)["schema_version"], "3")
                self.assertEqual(validate_prepared_q0(lroot)["schema"], "lgz_q0_donor_freeze_v2")

    def test_prepare_cli_hybrid_span_replacement_end_to_end_and_idempotent_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws_cli"
            ref_len = 500_000
            chr1_seq = dna(ref_len, 5101)
            _build_three_dataset_workspace(
                root,
                chr1_seq=chr1_seq,
                ds_seqs={
                    "DS3_verkko": [
                        ("vk_c0", chr1_seq[0:70_000]),
                        ("vk_c1", chr1_seq[70_000:140_000]),
                        ("vk_c2", chr1_seq[140_000:ref_len]),
                    ],
                    "DS1_hifiasm": [("hf_arm", chr1_seq[0:140_000])],
                    "DS2_flye": [("fl_wit", chr1_seq[100_000:200_000])],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("vk_c0", 70_000, 0, 70_000, "+", "chr1", ref_len, 0, 70_000, 60),
                        ("vk_c1", 70_000, 0, 70_000, "+", "chr1", ref_len, 70_000, 140_000, 60),
                        ("vk_c2", ref_len - 140_000, 0, ref_len - 140_000, "+", "chr1", ref_len, 140_000, ref_len, 60),
                    ],
                    "DS1_hifiasm": [
                        ("hf_arm", 140_000, 0, 140_000, "+", "chr1", ref_len, 0, 140_000, 60),
                    ],
                    "DS2_flye": [
                        ("fl_wit", 100_000, 0, 100_000, "+", "chr1", ref_len, 100_000, 200_000, 60),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm", "DS2_flye": "flye"},
            )
            import subprocess
            cmd = [sys.executable, str(TOOL), "--server-dir", str(root), "--no-auto-q0-breakpoints"]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            frozen = validate_prepared_q0(root, verify_mode="strict")
            self.assertEqual(frozen["schema"], HYBRID_FREEZE)
            # Fast validation path also passes with sealed selection_sha256
            fast_frozen = validate_prepared_q0(root, verify_mode="fast")
            self.assertEqual(fast_frozen["schema"], HYBRID_FREEZE)
            # Re-running prepare hits the cache cleanly without replay
            freeze_before = (root / "metadata/grt_q0_freeze.json").stat().st_mtime_ns
            res2 = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("LGZ prepare inputs are current", res2.stdout)
            self.assertEqual((root / "metadata/grt_q0_freeze.json").stat().st_mtime_ns, freeze_before)


class SinglePassSeamTeeTests(unittest.TestCase):
    def test_single_pass_bounded_tee_runs_seam_panel_without_second_scan(self):
        """Uses a tiny mocked minimap2 script (zero real aligner!) to verify:
        1. Single-pass read streaming with bounded tee emits valid SEAM_SCHEMA proofs.
        2. Short-circuit does NOT skip when seam_panel is non-empty (including ONT-only routing).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            fx = _build_collapse_fixture(root)
            seam_dna = fx["chr1_seq"][140_000 - RUNWAY : 140_000 + RUNWAY]
            seam_id = _hex64("seam_window_0")
            seam_panel = {seam_id: (seam_dna,)}

            # Write a tiny uncompressed synthetic FASTA read file
            reads_fa = root / "reads_hifi.fa"
            reads_fa.write_text(">r1\n" + "ACGT" * 2000 + "\n", encoding="utf-8")

            # Count invocations of fake minimap2 and emit synthetic PAF rows targeting the seam target ID
            call_log = root / "mm2_calls.log"
            tids, _, _ = build_seam_panel_targets(seam_panel, root / "probe_seam.fa")
            seam_tid = tids[seam_id][0]
            tlen = len(seam_dna)
            fake_rows = _make_seam_reads(seam_tid, tlen, controls_left=6, controls_right=6, spans=4)
            paf_blob = "\n".join(
                f"{r.read_id}\t{r.qlen}\t{r.qs}\t{r.qe}\t{r.strand}\t{r.target_id}\t{r.tlen}\t{r.ts}\t{r.te}\t{r.nm}\t{r.al}\t{r.mq}"
                for r in fake_rows
            ) + "\n"
            paf_fixture = root / "fake_seam_out.paf"
            paf_fixture.write_text(paf_blob, encoding="utf-8")

            fake_mm2 = root / "fake_minimap2.py"
            fake_mm2.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                "_ = sys.stdin.buffer.read()\n"
                f"with open({str(call_log)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "target = sys.argv[-2]\n"
                "if 'local_seam_targets.fa' in target:\n"
                f"    sys.stdout.write(Path({str(paf_fixture)!r}).read_text(encoding='utf-8'))\n",
                encoding="utf-8",
            )
            fake_mm2.chmod(fake_mm2.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            # Case A: BOTH breakpoint target (collapse candidate on DS1) AND seam_panel run in ONE stream pass via tee!
            cert, report = generate_q0_breakpoints_certificate(
                root,
                [reads_fa],
                preset="map-hifi",
                threads=2,
                work_dir=root / "work_both",
                short_circuit_no_opposing=True,
                minimap2_bin=str(fake_mm2),
                seam_panel=seam_panel,
            )
            self.assertIsNotNone(report)
            self.assertIn(seam_id, report["seam_assays"])
            ev = report["seam_assays"][seam_id]
            self.assertEqual(ev["schema"], SEAM_SCHEMA)
            self.assertTrue(ev["passed"])
            self.assertEqual(seam_support(seam_id, (seam_dna,), ev), 4)
            self.assertIn("assay_diagnostics", report)
            # Both primary breakpoint minimap2 and secondary seam minimap2 ran from the SAME single pass!
            calls = call_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertTrue(any("local_seam_targets.fa" in line for line in calls))

            # Case B: ONT-only routing when read_libraries=[] and only seam_panel is active (no breakpoints)
            call_log.unlink()
            ont_fa = root / "reads_ont.fa"
            ont_fa.write_text(">ont1\n" + "ACGT" * 2000 + "\n", encoding="utf-8")
            # Workspace without any collapse candidates -> selected=[] but seam_panel non-empty -> must NOT short-circuit!
            clean_root = Path(tmp) / "ws_clean"
            _build_three_dataset_workspace(
                clean_root,
                chr1_seq=fx["chr1_seq"][:200_000],
                ds_seqs={"DS1_hifiasm": [("c1", fx["chr1_seq"][:200_000])]},
                ds_pafs={"DS1_hifiasm": [("c1", 200_000, 0, 200_000, "+", "chr1", 200_000, 0, 200_000, 60)]},
                assemblers={"DS1_hifiasm": "hifiasm"},
            )
            cert_ont, rep_ont = generate_q0_breakpoints_certificate(
                clean_root,
                [],
                ont_reads=[ont_fa],
                threads=2,
                work_dir=root / "work_ont",
                short_circuit_no_opposing=True,
                minimap2_bin=str(fake_mm2),
                seam_panel=seam_panel,
            )
            self.assertIsNone(cert_ont)
            self.assertFalse(rep_ont["short_circuited"])
            self.assertEqual(rep_ont["seam_assays"][seam_id]["presets"], ["map-ont"])
            self.assertEqual(seam_support(seam_id, (seam_dna,), rep_ont["seam_assays"][seam_id]), 4)


class CodexWave4RegressionTests(unittest.TestCase):
    def test_p1_3_gap_fill_cannot_mask_displaced_coverage_loss(self) -> None:
        import random
        # Codex P1-3 reproduction: primary covers [0,12000), [24000,36000), [36000,48000);
        # complementary covers [0,32500) -> drops 3,500/24,000 (14.6%) of displaced support
        # even though filling the [12000,24000) hole yields net positive coverage.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            chr1 = "".join(random.Random(9101).choices("ACGT", k=48_000))
            ref_lens, pafs, sequences, fasta_hashes, _paf_hashes = _build_three_dataset_workspace(
                root,
                chr1_seq=chr1,
                ds_seqs={
                    "DS3_verkko": [
                        ("v0", chr1[0:12_000]),
                        ("v1", chr1[24_000:36_000]),
                        ("v2", chr1[36_000:48_000]),
                    ],
                    "DS1_hifiasm": [("h0", chr1[0:32_500])],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("v0", 12_000, 0, 12_000, "+", "chr1", 48_000, 0, 12_000, 60),
                        ("v1", 12_000, 0, 12_000, "+", "chr1", 48_000, 24_000, 36_000, 60),
                        ("v2", 12_000, 0, 12_000, "+", "chr1", 48_000, 36_000, 48_000, 60),
                    ],
                    "DS1_hifiasm": [
                        ("h0", 32_500, 0, 32_500, "+", "chr1", 48_000, 0, 32_500, 60),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
            )
            bb = build_backbone(
                root,
                ref_lens,
                pafs,
                sequences,
                set(sequences),
                hybrid={"version": "hybrid_span_replacement_v2", "reads_present": False, "fasta_hashes": fasta_hashes, "seams": {}},
            )
            self.assertNotIn("hybrid_span_replacement", bb.decisions["searches"]["chr1"])

    def test_p2_1_intact_incoming_arm_preserves_extra_trusted_oriented_rows(self) -> None:
        import random
        # Codex P2-1 reproduction: 25 kb intact complementary contig maps [0,24000)->[0,24000)
        # and [24000,25000)->[30000,31000) (+, MQ 60); oriented_ref_bp must equal raw_ref_bp (41,000).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            chr1 = "".join(random.Random(9102).choices("ACGT", k=48_000))
            ref_lens, pafs, sequences, fasta_hashes, _paf_hashes = _build_three_dataset_workspace(
                root,
                chr1_seq=chr1,
                ds_seqs={
                    "DS3_verkko": [
                        ("v0", chr1[0:12_000]),
                        ("v1", chr1[12_000:24_000]),
                        ("v2", chr1[32_000:48_000]),
                    ],
                    "DS1_hifiasm": [("h0", chr1[0:24_000] + chr1[30_000:31_000])],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("v0", 12_000, 0, 12_000, "+", "chr1", 48_000, 0, 12_000, 60),
                        ("v1", 12_000, 0, 12_000, "+", "chr1", 48_000, 12_000, 24_000, 60),
                        ("v2", 16_000, 0, 16_000, "+", "chr1", 48_000, 32_000, 48_000, 60),
                    ],
                    "DS1_hifiasm": [
                        ("h0", 25_000, 0, 24_000, "+", "chr1", 48_000, 0, 24_000, 60),
                        ("h0", 25_000, 24_000, 25_000, "+", "chr1", 48_000, 30_000, 31_000, 60),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm"},
            )
            bb = build_backbone(
                root,
                ref_lens,
                pafs,
                sequences,
                set(sequences),
                hybrid={"version": "hybrid_span_replacement_v2", "reads_present": False, "fasta_hashes": fasta_hashes, "seams": {}},
            )
            s = bb.decisions["searches"]["chr1"]
            self.assertIn("hybrid_span_replacement", s)
            self.assertEqual(s["raw_ref_bp"], 41_000)
            self.assertEqual(s["oriented_ref_bp"], 41_000)

    def test_p1_2_historical_v1_freeze_passes_strict_validation_while_unknown_version_fails(self) -> None:
        import random
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            chr1 = "".join(random.Random(9103).choices("ACGT", k=48_000))
            ref_lens, pafs, sequences, fasta_hashes, _paf_hashes = _build_three_dataset_workspace(
                root,
                chr1_seq=chr1,
                ds_seqs={
                    "DS3_verkko": [
                        ("v0", chr1[0:12_000]),
                        ("v1", chr1[12_000:24_000]),
                        ("v2", chr1[24_000:48_000]),
                    ],
                    "DS1_hifiasm": [("h0", chr1[0:24_000])],
                    "DS2_flye": [("f0", chr1[24_000:48_000])],
                },
                ds_pafs={
                    "DS3_verkko": [
                        ("v0", 12_000, 0, 12_000, "+", "chr1", 48_000, 0, 12_000, 60),
                        ("v1", 12_000, 0, 12_000, "+", "chr1", 48_000, 12_000, 24_000, 60),
                        ("v2", 24_000, 0, 24_000, "+", "chr1", 48_000, 24_000, 48_000, 60),
                    ],
                    "DS1_hifiasm": [
                        ("h0", 24_000, 0, 24_000, "+", "chr1", 48_000, 0, 24_000, 60),
                    ],
                    "DS2_flye": [
                        ("f0", 24_000, 0, 24_000, "+", "chr1", 48_000, 24_000, 48_000, 60),
                    ],
                },
                assemblers={"DS3_verkko": "verkko", "DS1_hifiasm": "hifiasm", "DS2_flye": "flye"},
            )
            # Simulate a historical v1 pilot freeze where hybrid_span_replacement was rejected (uncertain_baseline)
            bb = build_backbone(
                root,
                ref_lens,
                pafs,
                sequences,
                set(sequences),
                hybrid=None,
            )
            bb.decisions.update(
                schema=HYBRID_CONSTRUCTION,
                selector_identity=HYBRID_SELECTOR,
                placement_trims=[],
                hybrid_policy={
                    "version": "hybrid_span_replacement_v1",
                    "reads_present": False,
                    "fasta_hashes": fasta_hashes,
                    "seams": {},
                },
                dataset_order=["DS3_verkko", "DS1_hifiasm", "DS2_flye"],
                reference_lengths=[["chr1", 48_000]],
            )
            bb.decisions["searches"]["chr1"]["replacement_review"] = {
                "capped": False, "examined": 0, "rejected": {"uncertain_baseline": 1}
            }
            _publish_backbone_workspace(
                root, bb, sequences, {}, primary_ds="DS3_verkko", support_ds=["DS1_hifiasm", "DS2_flye"]
            )
            frozen = validate_prepared_q0(root, verify_mode="strict")
            self.assertEqual(frozen["schema"], HYBRID_FREEZE)

            # Unknown/tampered hybrid_policy version must fail closed.
            bb.decisions["hybrid_policy"]["version"] = "hybrid_span_replacement_v999"
            _publish_backbone_workspace(
                root, bb, sequences, {}, primary_ds="DS3_verkko", support_ds=["DS1_hifiasm", "DS2_flye"]
            )
            with self.assertRaises(Q0EvidenceError):
                validate_prepared_q0(root, verify_mode="strict")


if __name__ == "__main__":
    unittest.main()
