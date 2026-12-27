"""Tests for fast-stat stamps, single-pass binary PAF scans, lazy reference, and parallel dovetail planning."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import runtime_verification as rv
from server.tests.test_q0_admission import dna
from lgz_core import common as lgz_common
from lgz_core import donor_assignment_policy as dap
from lgz_core import repair_structural as rs
from lgz_core.q0_sources import SourceKey
from lgz_core.source_intervals import SourceAuthorization
from lgz_core.stage_io import gap_objects, json_hash, path_sequence, stable_id


def _write_wrapped_fasta_with_fai(path: Path, records: list[tuple[str, str]], width: int = 80) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fai_path = path.with_name(path.name + ".fai")
    fai_lines = []
    offset = 0
    with path.open("wb") as handle:
        for name, seq in records:
            header = f">{name}\n".encode("ascii")
            handle.write(header)
            offset += len(header)
            seq_offset = offset
            seq_bytes = seq.encode("ascii")
            for i in range(0, len(seq_bytes), width):
                chunk = seq_bytes[i : i + width] + b"\n"
                handle.write(chunk)
                offset += len(chunk)
            linebases = min(width, len(seq_bytes))
            linewidth = linebases + 1
            fai_lines.append(f"{name}\t{len(seq_bytes)}\t{seq_offset}\t{linebases}\t{linewidth}\n")
    fai_path.write_text("".join(fai_lines), encoding="utf-8", newline="")
    return fai_path


def _write_padded_paf(path: Path, real_rows: list[str], *, min_bytes: int, filler_q: str, filler_t: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    filler = (
        f"{filler_q}\t10000\t0\t5000\t+\t{filler_t}\t10000\t0\t5000\t5000\t5000\t60\t"
        f"tp:A:P\tcg:Z:5000=\n"
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        written = 0
        for row in real_rows:
            line = row.rstrip("\r\n") + "\n"
            handle.write(line)
            written += len(line)
        if written < min_bytes:
            reps = ((min_bytes - written) // len(filler)) + 4
            block = filler * 256
            while reps >= 256:
                handle.write(block)
                reps -= 256
            if reps > 0:
                handle.write(filler * reps)


def _flip_byte_same_stat(path: Path, offset: int) -> None:
    st = path.stat()
    raw = bytearray(path.read_bytes())
    cur = raw[offset]
    raw[offset] = ord("C") if cur != ord("C") else ord("G")
    path.write_bytes(bytes(raw))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def _make_fake_minimap2(path: Path) -> dict[str, str]:
    """Deterministic Python fake minimap2 that aligns overlapping right.fa vs left.fa windows."""
    script = """#!/usr/bin/env python3
import sys
from pathlib import Path

if "--version" in sys.argv:
    print("2.28-test")
    sys.exit(0)

out = Path(sys.argv[sys.argv.index("-o") + 1])
target_fa = Path(sys.argv[-2])
query_fa = Path(sys.argv[-1])

def read_one(p):
    lines = [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return lines[0][1:].split()[0], "".join(lines[1:]).upper()

rc_table = str.maketrans("ACGTNacgtn", "TGCANtgcan")
def rc(s):
    return s.translate(rc_table)[::-1]

tname, tseq = read_one(target_fa)
qname, qseq = read_one(query_fa)

# Search for dovetail overlap between left(qseq) and right(tseq) on both orientations:
# Case 1 (+/+): suffix of qseq matches prefix of tseq -> strand="+"
# Case 2 (-/+): prefix of qseq (rc'd) matches prefix of tseq -> strand="-", q=[0, ov), t=[0, ov)
# Case 3 (+/-): suffix of qseq matches suffix of tseq (rc'd) -> strand="-", q=[len(q)-ov, len(q)), t=[len(t)-ov, len(t))
# Case 4 (-/-): prefix of qseq matches suffix of tseq -> strand="+", q=[0, ov), t=[len(t)-ov, len(t))
hits = []
checks = [
    ("+", qseq, tseq, False, False),
    ("-", rc(qseq), tseq, True, False),
    ("-", qseq, rc(tseq), False, True),
    ("+", rc(qseq), rc(tseq), True, True),
]
for strand, qo, to, q_rev, t_rev in checks:
    seed = to[:200]
    pos = qo.find(seed)
    while pos >= 0:
        ov = len(qo) - pos
        if 2000 <= ov <= len(to):
            a_seq = qo[pos:]
            b_seq = to[:ov]
            matches = sum(x == y for x, y in zip(a_seq, b_seq))
            if 1000 * matches >= 995 * ov:
                qa, qb = (0, ov) if q_rev else (len(qseq) - ov, len(qseq))
                ta, tb = (len(tseq) - ov, len(tseq)) if t_rev else (0, ov)
                hits.append(
                    f"{qname}\\t{len(qseq)}\\t{qa}\\t{qb}\\t{strand}\\t"
                    f"{tname}\\t{len(tseq)}\\t{ta}\\t{tb}\\t{matches}\\t{ov}\\t60\\tcg:Z:{ov}M\\n"
                )
        pos = qo.find(seed, pos + 1)

out.write_text("".join(hits), encoding="utf-8", newline="")
"""
    path.write_text(script, encoding="utf-8", newline="")
    path.chmod(0o755)
    return {
        "resolved": str(path),
        "sha256": lgz_common.sha256_file(path),
        "version": "2.28-test",
    }


def _build_large_dovetail_workspace(
    root: Path,
    *,
    secondary_limit_enabled: bool = True,
    include_q0_chr_stamps: bool = True,
    min_large_bytes: int = rv.FAST_STAT_MIN_BYTES + 32768,
) -> dict[str, object]:
    """Build a multi-chromosome, multi-dataset sealed workspace with >=1 MiB PAFs and reference FASTA."""
    root = root.resolve()
    for rel in (
        "metadata",
        "data/reference",
        "data/datasets",
        "runs/ds_a_vs_ref",
        "runs/ds_b_vs_ref",
        "runs/chr_chr1/ds_a_vs_self",
        "runs/chr_chr1/ds_a_vs_ds_b",
        "runs/chr_chr2/ds_b_vs_self",
        "runs/chr_chr2/ds_a_vs_ds_b",
        "runs/chr_chr3/ds_a_vs_self",
        "grt/checkpoints",
        ".runtime/run_all/checkpoints",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)

    # chr1: 2 dovetail gaps on ds_a (3 contigs: a1+, a2-, a3+) -> both need bounded_pair_records.
    # chr2: 2 dovetail gaps on ds_b (3 contigs: b1+, b2+, b3+); b1<->b2 has bound_self proof, b2<->b3 needs bounded.
    # chr3: 1 non-overlapping gap on ds_a + ~1.05 MiB padding so ref.fa >= 1 MiB.
    chr1_seq = dna(34000, 1001)
    chr2_seq = dna(34000, 2002)
    chr3_seq = dna(30000, 3003) + ("ACGTACGTTGCATGCATTCG" * 54000)  # ~1.11 MiB

    ref_fa = root / "data/reference/ref.fa"
    ref_fai = _write_wrapped_fasta_with_fai(
        ref_fa,
        [("chr1", chr1_seq), ("chr2", chr2_seq), ("chr3", chr3_seq)],
    )
    (root / "metadata/reference.tsv").write_text(
        "reference_name\tspecies_name\tassembly_label\tfasta_relpath\tfai_relpath\n"
        "ref\tsp\tlbl\tdata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
        encoding="utf-8",
        newline="",
    )

    # Helper to flip one internal base in the overlap (still >=99.5% identity) without breaking 200bp prefix seed.
    def tweak(s: str, pos: int) -> str:
        return s[:pos] + ("C" if s[pos] != "C" else "G") + s[pos + 1 :]

    # chr1 contigs (ds_a):
    # a1: [0, 13000) (+)
    # a2: [9000, 25000) (-) -> overlaps a1 by 4000 bp (9000..13000)
    # a3: [21000, 34000) (+) -> overlaps a2 by 4000 bp (21000..25000)
    a1_seq = chr1_seq[0:13000]
    a2_fwd = tweak(chr1_seq[9000:25000], 1500)
    a2_seq = lgz_common.reverse_complement(a2_fwd)
    a3_seq = tweak(chr1_seq[21000:34000], 1500)
    # chr3 non-overlapping contigs (ds_a): c1 [0, 10000), c2 [20000, 30000) -> 10 kb apart, no overlap.
    c1_seq = chr3_seq[0:10000]
    c2_seq = chr3_seq[20000:30000]

    # chr2 contigs (ds_b):
    # b1: [0, 13000) (+)
    # b2: [9000, 25000) (+) -> overlaps b1 by 4000 bp (9000..13000), proven in bound_self PAF!
    # b3: [21000, 34000) (+) -> overlaps b2 by 4000 bp (21000..25000), needs bounded_pair_records!
    b1_seq = chr2_seq[0:13000]
    b2_seq = tweak(chr2_seq[9000:25000], 1500)
    b3_seq = tweak(chr2_seq[21000:34000], 1500)

    sources = {
        ("ds_a", "a1"): a1_seq,
        ("ds_a", "a2"): a2_seq,
        ("ds_a", "a3"): a3_seq,
        ("ds_a", "c1"): c1_seq,
        ("ds_a", "c2"): c2_seq,
        ("ds_b", "b1"): b1_seq,
        ("ds_b", "b2"): b2_seq,
        ("ds_b", "b3"): b3_seq,
    }

    ds_a_fa = root / "data/datasets/ds_a.fa"
    ds_b_fa = root / "data/datasets/ds_b.fa"
    _write_wrapped_fasta_with_fai(
        ds_a_fa,
        [("a1", a1_seq), ("a2", a2_seq), ("a3", a3_seq), ("c1", c1_seq), ("c2", c2_seq)],
    )
    _write_wrapped_fasta_with_fai(
        ds_b_fa,
        [("b1", b1_seq), ("b2", b2_seq), ("b3", b3_seq)],
    )

    # vs_ref PAFs (>=1 MiB each).
    chr1_len, chr2_len, chr3_len = len(chr1_seq), len(chr2_seq), len(chr3_seq)
    ds_a_paf = root / "runs/ds_a_vs_ref/result.paf"
    _write_padded_paf(
        ds_a_paf,
        [
            f"a1\t{len(a1_seq)}\t0\t{len(a1_seq)}\t+\tchr1\t{chr1_len}\t0\t13000\t13000\t13000\t60\ttp:A:P\tcg:Z:13000M",
            f"a2\t{len(a2_seq)}\t0\t{len(a2_seq)}\t-\tchr1\t{chr1_len}\t9000\t25000\t15999\t16000\t60\ttp:A:P\tcg:Z:16000M",
            f"a3\t{len(a3_seq)}\t0\t{len(a3_seq)}\t+\tchr1\t{chr1_len}\t21000\t34000\t12999\t13000\t60\ttp:A:P\tcg:Z:13000M",
            f"c1\t{len(c1_seq)}\t0\t{len(c1_seq)}\t+\tchr3\t{chr3_len}\t0\t10000\t10000\t10000\t60\ttp:A:P\tcg:Z:10000M",
            f"c2\t{len(c2_seq)}\t0\t{len(c2_seq)}\t+\tchr3\t{chr3_len}\t20000\t30000\t10000\t10000\t60\ttp:A:P\tcg:Z:10000M",
        ],
        min_bytes=min_large_bytes,
        filler_q="pad_a",
        filler_t="chr_pad",
    )
    ds_b_paf = root / "runs/ds_b_vs_ref/result.paf"
    _write_padded_paf(
        ds_b_paf,
        [
            f"b1\t{len(b1_seq)}\t0\t{len(b1_seq)}\t+\tchr2\t{chr2_len}\t0\t13000\t13000\t13000\t60\ttp:A:P\tcg:Z:13000M",
            f"b2\t{len(b2_seq)}\t0\t{len(b2_seq)}\t+\tchr2\t{chr2_len}\t9000\t25000\t15999\t16000\t60\ttp:A:P\tcg:Z:16000M",
            f"b3\t{len(b3_seq)}\t0\t{len(b3_seq)}\t+\tchr2\t{chr2_len}\t21000\t34000\t12999\t13000\t60\ttp:A:P\tcg:Z:13000M",
        ],
        min_bytes=min_large_bytes,
        filler_q="pad_b",
        filler_t="chr_pad",
    )

    sec_flag = "--secondary=yes -N 5" if secondary_limit_enabled else "--secondary=no"
    cmd_a = root / "runs/ds_a_vs_ref/command.sh"
    cmd_b = root / "runs/ds_b_vs_ref/command.sh"
    cmd_a.write_text(f"minimap2 -x asm5 -c {sec_flag} ../../data/reference/ref.fa ../../data/datasets/ds_a.fa\n", encoding="utf-8")
    cmd_b.write_text(f"minimap2 -x asm5 -c {sec_flag} ../../data/reference/ref.fa ../../data/datasets/ds_b.fa\n", encoding="utf-8")

    # Matrix PAFs (>=1 MiB each).
    chr1_self_paf = root / "runs/chr_chr1/ds_a_vs_self/result.paf"
    chr1_cross_paf = root / "runs/chr_chr1/ds_a_vs_ds_b/result.paf"
    chr2_self_paf = root / "runs/chr_chr2/ds_b_vs_self/result.paf"
    chr2_cross_paf = root / "runs/chr_chr2/ds_a_vs_ds_b/result.paf"
    chr3_self_paf = root / "runs/chr_chr3/ds_a_vs_self/result.paf"

    _write_padded_paf(chr1_self_paf, [], min_bytes=min_large_bytes, filler_q="pad_m1", filler_t="pad_m2")
    _write_padded_paf(chr1_cross_paf, [], min_bytes=min_large_bytes, filler_q="pad_c1", filler_t="pad_c2")
    # Put verified b1<->b2 dovetail row in chr2 bound_self PAF so b1<->b2 proves via bound_self!
    b1_b2_row = f"b1\t{len(b1_seq)}\t9000\t13000\t+\tb2\t{len(b2_seq)}\t0\t4000\t3999\t4000\t60\ttp:A:P\tcg:Z:4000M"
    _write_padded_paf(chr2_self_paf, [b1_b2_row], min_bytes=min_large_bytes, filler_q="pad_m3", filler_t="pad_m4")
    _write_padded_paf(chr2_cross_paf, [], min_bytes=min_large_bytes, filler_q="pad_c3", filler_t="pad_c4")
    _write_padded_paf(chr3_self_paf, [], min_bytes=min_large_bytes, filler_q="pad_m5", filler_t="pad_m6")

    # Trusted self_batch_manifest.json for chr2/ds_b_vs_self so b1<->b2 hits bound_self route.
    runner_sha = lgz_common.sha256_file(Path(rs.__file__).resolve().parents[1] / "self_alignment_batches.py")
    chr2_manifest = root / "runs/chr_chr2/ds_b_vs_self/self_batch_manifest.json"
    chr2_manifest.write_text(
        json.dumps({"version": 1, "identities": {"batch_runner": runner_sha, "tool": "0" * 64}}) + "\n",
        encoding="utf-8",
    )

    # q0_alignment_inputs.json descriptors.
    chr1_desc = root / "runs/chr_chr1/q0_alignment_inputs.json"
    chr1_desc.write_text(
        json.dumps(
            {
                "version": 1,
                "chromosome": "chr1",
                "alignments": [
                    {"kind": "self", "query_dataset": "ds_a", "target_dataset": "ds_a", "paf": "runs/chr_chr1/ds_a_vs_self/result.paf"},
                    {"kind": "cross", "query_dataset": "ds_a", "target_dataset": "ds_b", "paf": "runs/chr_chr1/ds_a_vs_ds_b/result.paf"},
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    chr2_desc = root / "runs/chr_chr2/q0_alignment_inputs.json"
    chr2_desc.write_text(
        json.dumps(
            {
                "version": 1,
                "chromosome": "chr2",
                "alignments": [
                    {"kind": "self", "query_dataset": "ds_b", "target_dataset": "ds_b", "paf": "runs/chr_chr2/ds_b_vs_self/result.paf"},
                    {"kind": "cross", "query_dataset": "ds_a", "target_dataset": "ds_b", "paf": "runs/chr_chr2/ds_a_vs_ds_b/result.paf"},
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    chr3_desc = root / "runs/chr_chr3/q0_alignment_inputs.json"
    chr3_desc.write_text(
        json.dumps(
            {
                "version": 1,
                "chromosome": "chr3",
                "alignments": [
                    {"kind": "self", "query_dataset": "ds_a", "target_dataset": "ds_a", "paf": "runs/chr_chr3/ds_a_vs_self/result.paf"},
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Outer q0_chr checkpoints (with size + mtime_ns outputs, bound inside grt_q0_evidence.json!).
    q0_chr_cps = []
    for chrom, pafs in (
        ("chr1", [chr1_self_paf, chr1_cross_paf]),
        ("chr2", [chr2_self_paf, chr2_cross_paf]),
        ("chr3", [chr3_self_paf]),
    ):
        cp_path = root / f".runtime/run_all/checkpoints/q0_chr-{chrom}.0123456789abcdef.json"
        if include_q0_chr_stamps:
            outputs = [
                {
                    "path": p.relative_to(root).as_posix(),
                    "size": p.stat().st_size,
                    "mtime_ns": p.stat().st_mtime_ns,
                }
                for p in pafs
            ]
        else:
            outputs = [
                {
                    "path": p.relative_to(root).as_posix(),
                    "size": p.stat().st_size,
                    "sha256": lgz_common.sha256_file(p),
                }
                for p in pafs
            ]
        cp_path.write_text(
            json.dumps(
                {
                    "status": "success",
                    "kind": "q0_chromosome_alignments",
                    "unit_id": f"q0_chr:{chrom}",
                    "outputs": outputs,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        q0_chr_cps.append(cp_path)

    # metadata/grt_q0_evidence.json
    matrix_files = [
        chr1_desc,
        chr1_self_paf,
        chr1_cross_paf,
        chr2_desc,
        chr2_self_paf,
        chr2_cross_paf,
        chr2_manifest,
        chr3_desc,
        chr3_self_paf,
        *q0_chr_cps,
    ]
    q0_evidence_path = root / "metadata/grt_q0_evidence.json"
    q0_evidence_path.write_text(
        json.dumps(
            {
                "inputs": [
                    {
                        "path": p.relative_to(root).as_posix(),
                        "size": p.stat().st_size,
                        "sha256": lgz_common.sha256_file(p),
                    }
                    for p in matrix_files
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # metadata/grt_q0_selection.json
    def sel_slice(ds: str, contig: str, length: int, ori: str = "+") -> dict[str, object]:
        return {
            "source": {"dataset": ds, "contig": contig},
            "orientation": ori,
            "interval": {"start": 0, "end": length},
        }

    join_unknown = {"kind": "reference_unknown", "n_bp": 100}
    selection_doc = {
        "construction": {
            "evidence": {
                "ds_a": {"artifact": "runs/ds_a_vs_ref/result.paf"},
                "ds_b": {"artifact": "runs/ds_b_vs_ref/result.paf"},
            },
            "searches": {
                "chr1": {
                    "path": {
                        "slices": [
                            sel_slice("ds_a", "a1", len(a1_seq), "+"),
                            sel_slice("ds_a", "a2", len(a2_seq), "-"),
                            sel_slice("ds_a", "a3", len(a3_seq), "+"),
                        ],
                        "joins": [join_unknown, join_unknown],
                    }
                },
                "chr2": {
                    "path": {
                        "slices": [
                            sel_slice("ds_b", "b1", len(b1_seq), "+"),
                            sel_slice("ds_b", "b2", len(b2_seq), "+"),
                            sel_slice("ds_b", "b3", len(b3_seq), "+"),
                        ],
                        "joins": [join_unknown, join_unknown],
                    }
                },
                "chr3": {
                    "path": {
                        "slices": [
                            sel_slice("ds_a", "c1", len(c1_seq), "+"),
                            sel_slice("ds_a", "c2", len(c2_seq), "+"),
                        ],
                        "joins": [join_unknown],
                    }
                },
            },
        }
    }
    (root / "metadata/grt_q0_selection.json").write_text(json.dumps(selection_doc) + "\n", encoding="utf-8")

    # grt/checkpoints/donor_freeze.json + metadata/grt_stage_status.tsv
    input_files = [ref_fa, ds_a_paf, ds_b_paf, cmd_a, cmd_b]
    input_entries = [
        {"path": p.relative_to(root).as_posix(), "sha256": lgz_common.sha256_file(p)}
        for p in input_files
    ]
    input_stamps = {
        p.relative_to(root).as_posix(): rv.file_stat_stamp(p)
        for p in input_files
    }
    donor_cp = {
        "stage": "donor_freeze",
        "status": "success",
        "fingerprint_payload": {
            "inputs": input_entries,
            "repair_matrix_manifest_sha256": lgz_common.sha256_file(q0_evidence_path),
        },
        "input_stamps": input_stamps,
    }
    donor_cp_path = root / "grt/checkpoints/donor_freeze.json"
    donor_cp_path.write_text(json.dumps(donor_cp, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    donor_cp_sha = lgz_common.sha256_file(donor_cp_path)
    (root / "metadata/grt_stage_status.tsv").write_text(
        "stage\tq_input_version\tq_input_sha256\tq_output_version\tq_output_sha256\tdonor_set_id\tstatus\tcheckpoint_relpath\tcheckpoint_sha256\n"
        f"donor_freeze\tq0\t{'0' * 64}\tq0\t{'0' * 64}\td0\tsuccess\tgrt/checkpoints/donor_freeze.json\t{donor_cp_sha}\n",
        encoding="utf-8",
        newline="",
    )

    # Build q0_paths and gap_objects.
    def src_seg(ds: str, contig: str, ori: str = "+") -> dict[str, object]:
        n = len(sources[ds, contig])
        return {
            "segment_kind": "source",
            "dataset_name": ds,
            "contig_name": contig,
            "source_start": 1,
            "source_end": n,
            "length": n,
            "orientation": ori,
            "source_card_key": "",
            "evidence_ids": [],
        }

    def gap_seg() -> dict[str, object]:
        return {
            "segment_kind": "gap",
            "dataset_name": "",
            "contig_name": "",
            "source_start": 0,
            "source_end": 0,
            "length": 100,
            "orientation": "+",
            "source_card_key": "",
            "evidence_ids": [],
        }

    q0_paths = {
        "chr1": [src_seg("ds_a", "a1", "+"), gap_seg(), src_seg("ds_a", "a2", "-"), gap_seg(), src_seg("ds_a", "a3", "+")],
        "chr2": [src_seg("ds_b", "b1", "+"), gap_seg(), src_seg("ds_b", "b2", "+"), gap_seg(), src_seg("ds_b", "b3", "+")],
        "chr3": [src_seg("ds_a", "c1", "+"), gap_seg(), src_seg("ds_a", "c2", "+")],
    }
    q0_records = {chrom: path_sequence(path, sources) for chrom, path in q0_paths.items()}
    gaps = [g for chrom in ("chr1", "chr2", "chr3") for g in gap_objects(chrom, "q0", q0_records[chrom])]

    # Build SourceAuthorization + AssignmentPolicy + LocusEvidence.
    policy_doc = {
        "schema": dap.POLICY,
        "axes": ["chr1", "chr2", "chr3"],
        "sources": [
            {"dataset": ds, "contig": ctg, "seq_length": len(seq), "targets": []}
            for (ds, ctg), seq in sorted(sources.items())
        ],
    }

    def make_authorization() -> SourceAuthorization:
        policy = dap.AssignmentPolicy(policy_doc)
        policy.prepare = donor_cp["fingerprint_payload"]
        policy.locus = dap.LocusEvidence(root, sources, input_entries)
        policy.paths = q0_paths
        source_lengths = {SourceKey(*key): len(seq) for key, seq in sources.items()}
        auth = SourceAuthorization(
            source_lengths,
            {},
            set(source_lengths),
            fingerprint="auth-fp-1",
            chromosomes=("chr1", "chr2", "chr3"),
        )
        auth.assignment_policy = policy
        return auth

    minimap = _make_fake_minimap2(root / "fake_minimap2.py")
    return {
        "root": root,
        "sources": sources,
        "q0_paths": q0_paths,
        "gaps": gaps,
        "minimap": minimap,
        "make_authorization": make_authorization,
        "large_files": {
            "ref": ref_fa.resolve(),
            "ds_a_ref": ds_a_paf.resolve(),
            "ds_b_ref": ds_b_paf.resolve(),
            "chr1_self": chr1_self_paf.resolve(),
            "chr1_cross": chr1_cross_paf.resolve(),
            "chr2_self": chr2_self_paf.resolve(),
            "chr2_cross": chr2_cross_paf.resolve(),
            "chr3_self": chr3_self_paf.resolve(),
        },
        "q0_chr_cps": q0_chr_cps,
        "ref_fa": ref_fa,
        "ref_fai": ref_fai,
    }


class DovetailFastTests(unittest.TestCase):
    def test_plan_dovetails_fast_stat_skips_all_large_hashes_and_uses_lazy_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp))
            root = ws["root"]
            temp_dir = root / "tmp_run"
            temp_dir.mkdir()
            auth = ws["make_authorization"]()

            hashed_large: list[Path] = []
            real_sha = rs.sha256_file

            def spy_sha(p):
                p_obj = Path(p)
                if p_obj.is_file() and p_obj.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                    hashed_large.append(p_obj.resolve())
                return real_sha(p)

            with (
                mock.patch.object(rs, "sha256_file", side_effect=spy_sha),
                mock.patch.object(rs, "read_fasta", side_effect=AssertionError("eager read_fasta must not run")),
            ):
                paths, events, evidence = rs.stage0_dovetails(
                    root, temp_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth, threads=4
                )

            # All 4 dovetails (2 on chr1, 2 on chr2) resolved; chr3 non-overlapping gap untouched.
            self.assertEqual(len(events), 4)
            self.assertEqual(len(evidence), 4)
            self.assertEqual(Counter(e["chr"] for e in events), {"chr1": 2, "chr2": 2})
            self.assertEqual(len(paths["chr3"]), 3)
            # ZERO hashes on any >=1 MiB file (reference FASTA, vs_ref PAFs, matrix self/cross PAFs).
            self.assertEqual(hashed_large, [])
            # Reference loaded lazily via FAI; untouched chr3 never materialized.
            refs = auth.assignment_policy.locus.reference
            self.assertIsInstance(refs, rs._LazyReferenceFasta)
            self.assertIsNone(refs["chr3"]._full)
            # Confirm route kinds: 1 bound_self (chr2 b1<->b2) and 3 bounded.
            routes = [
                json.loads((temp_dir / "dovetail" / e["object_id"] / "witness.json").read_bytes())["route"]["kind"]
                for e in events
            ]
            self.assertEqual(Counter(routes), {"bound_self": 1, "bounded": 3})

    def test_tamper_detection_escalates_and_fails_closed(self):
        # A. Stamped files: size mismatch, mtime+byte mismatch, and strict same-stat flip all fail closed.
        for label, key, mode in (
            ("vs_ref_append", "ds_a_ref", "append"),
            ("vs_ref_mtime_flip", "ds_a_ref", "mtime_flip"),
            ("matrix_self_append", "chr1_self", "append"),
            ("matrix_cross_mtime_flip", "chr1_cross", "mtime_flip"),
            ("reference_append", "ref", "append"),
            ("strict_same_stat_matrix", "chr2_self", "strict_same_stat"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ws = _build_large_dovetail_workspace(Path(tmp))
                root = ws["root"]
                target = ws["large_files"][key]
                if mode == "append":
                    with target.open("ab") as handle:
                        handle.write(b"x\t10\t0\t10\t+\ty\t10\t0\t10\t10\t10\t60\tcg:Z:10=\n" if target.suffix == ".paf" else b"ACGT\n")
                elif mode == "mtime_flip":
                    st = target.stat()
                    raw = bytearray(target.read_bytes())
                    raw[len(raw) // 2] = ord("C") if raw[len(raw) // 2] != ord("C") else ord("G")
                    target.write_bytes(bytes(raw))
                    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
                elif mode == "strict_same_stat":
                    _flip_byte_same_stat(target, len(target.read_bytes()) // 2)

                temp_dir = root / "tmp_run"
                temp_dir.mkdir()
                auth = ws["make_authorization"]()
                if mode == "strict_same_stat":
                    with rv.strict_audit(), self.assertRaises(SystemExit):
                        rs.stage0_dovetails(
                            root, temp_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth, threads=2
                        )
                else:
                    with self.assertRaises(SystemExit):
                        rs.stage0_dovetails(
                            root, temp_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth, threads=2
                        )

        # B. Matrix PAF without q0_chr mtime_ns stamps still fails closed via grt_q0_evidence recorded size!
        with self.subTest(case="matrix_no_mtime_stamp_size_mismatch"), tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp), include_q0_chr_stamps=False)
            target = ws["large_files"]["chr1_self"]
            with target.open("ab") as handle:
                handle.write(b"x\t10\t0\t10\t+\ty\t10\t0\t10\t10\t10\t60\tcg:Z:10=\n")
            temp_dir = ws["root"] / "tmp_run"
            temp_dir.mkdir()
            with self.assertRaises(SystemExit):
                rs.stage0_dovetails(
                    ws["root"], temp_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"],
                    ws["minimap"], ws["make_authorization"](), threads=2,
                )

        # C. Forging a q0_chr outer checkpoint JSON to match a tampered PAF is rejected (checkpoint SHA mismatch).
        with self.subTest(case="forged_q0_chr_checkpoint_ignored"), tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp))
            target = ws["large_files"]["chr1_self"]
            with target.open("ab") as handle:
                handle.write(b"x\t10\t0\t10\t+\ty\t10\t0\t10\t10\t10\t60\tcg:Z:10=\n")
            cp_path = ws["q0_chr_cps"][0]
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
            cp["outputs"][0]["size"] = target.stat().st_size
            cp["outputs"][0]["mtime_ns"] = target.stat().st_mtime_ns
            cp_path.write_text(json.dumps(cp) + "\n", encoding="utf-8")
            temp_dir = ws["root"] / "tmp_run"
            temp_dir.mkdir()
            with self.assertRaises(SystemExit):
                rs.stage0_dovetails(
                    ws["root"], temp_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"],
                    ws["minimap"], ws["make_authorization"](), threads=2,
                )

    def test_strict_mode_hashes_each_large_file_at_most_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp))
            root = ws["root"]
            temp_dir = root / "tmp_run"
            temp_dir.mkdir()
            auth = ws["make_authorization"]()

            counts: Counter[Path] = Counter()
            real_sha = rs.sha256_file

            def spy_sha(p):
                p_obj = Path(p)
                if p_obj.is_file() and p_obj.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                    counts[p_obj.resolve()] += 1
                return real_sha(p)

            with rv.strict_audit(), mock.patch.object(rs, "sha256_file", side_effect=spy_sha):
                _, events, _ = rs.stage0_dovetails(
                    root, temp_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth, threads=4
                )

            self.assertEqual(len(events), 4)
            # Every touched >=1 MiB file hashed EXACTLY once (no duplicate re-hashes across table/rivals/matrix).
            for key in ("ref", "ds_a_ref", "ds_b_ref", "chr1_self", "chr1_cross", "chr2_self", "chr2_cross"):
                self.assertEqual(counts[ws["large_files"][key]], 1, key)
            # Non-overlapping chr3 matrix PAF was never touched!
            self.assertEqual(counts[ws["large_files"]["chr3_self"]], 0)

    def test_verify_cached_evidence_fast_stat_skip_scan_strict_dedup_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp))
            root = ws["root"]
            auth = ws["make_authorization"]()
            step1_dir = root / "grt/evidence/step1"
            step2_dir = root / "grt/evidence/step2"
            step1_dir.mkdir(parents=True)
            step2_dir.mkdir(parents=True)

            _, events, _ = rs.stage0_dovetails(
                root, step1_dir, "run1", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth, threads=2
            )
            # Publish step1 & step2 evidence/checkpoints so verify_cached_evidence("step2") checks both producers.
            for stage, sdir in (("step1", step1_dir), ("step2", step2_dir)):
                (sdir / "assignment_decisions.json").write_text("[]\n", encoding="utf-8")
                if stage == "step2":
                    (sdir / "suppressed_overlap_intervals.json").write_text("[]\n", encoding="utf-8")
                    (sdir / "events.jsonl").write_text("", encoding="utf-8")
                    out_rels = [
                        f"grt/evidence/{stage}/suppressed_overlap_intervals.json",
                        f"grt/evidence/{stage}/events.jsonl",
                    ]
                else:
                    (sdir / "events.jsonl").write_text(
                        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
                    )
                    out_rels = [
                        f"grt/evidence/{stage}/suppressed_overlap_intervals.json",
                        f"grt/evidence/{stage}/events.jsonl",
                        *[f"grt/evidence/{stage}/dovetail/{e['object_id']}/witness.json" for e in events],
                    ]
                cp = {
                    "stage": stage,
                    "status": "success",
                    "fingerprint_payload": {"stage0_dovetail": "before_mummer_v1"},
                    "output_hashes": {rel: lgz_common.sha256_file(root / rel) for rel in out_rels},
                }
                (root / f"grt/checkpoints/{stage}.json").write_text(json.dumps(cp) + "\n", encoding="utf-8")

            policy = auth.assignment_policy
            # 1. Default fast mode: 0 hashes on >=1 MiB files AND never streams self PAFs!
            hashed_large: list[Path] = []
            real_sha = rs.sha256_file

            def spy_sha(p):
                p_obj = Path(p)
                if p_obj.is_file() and p_obj.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                    hashed_large.append(p_obj.resolve())
                return real_sha(p)

            with (
                mock.patch.object(rs, "sha256_file", side_effect=spy_sha),
                mock.patch.object(rs, "_scan_one_matrix_paf", side_effect=AssertionError("verify_only must not scan")),
            ):
                policy.verify_cached_evidence("step2")
            self.assertEqual(hashed_large, [])

            # 2. Strict mode: every >=1 MiB file hashed AT MOST ONCE across matrix_pairs + rival_pair_files + bound_file.
            counts: Counter[Path] = Counter()

            def count_sha(p):
                p_obj = Path(p)
                if p_obj.is_file() and p_obj.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                    counts[p_obj.resolve()] += 1
                return real_sha(p)

            with rv.strict_audit(), mock.patch.object(rs, "sha256_file", side_effect=count_sha):
                policy.verify_cached_evidence("step2")
            for key in ("ref", "ds_a_ref", "ds_b_ref", "chr1_self", "chr1_cross", "chr2_self", "chr2_cross"):
                self.assertEqual(counts[ws["large_files"][key]], 1, key)

            # 3. Tampering vs_ref PAF escalates and fails closed in verify_cached_evidence.
            target = ws["large_files"]["ds_a_ref"]
            with target.open("ab") as handle:
                handle.write(b"x\t10\t0\t10\t+\ty\t10\t0\t10\t10\t10\t60\tcg:Z:10=\n")
            with self.assertRaises(SystemExit):
                policy.verify_cached_evidence("step2")

    def test_bit_exact_parity_serial_vs_parallel_and_backward_compat(self):
        for sec_enabled in (True, False):
            with self.subTest(secondary_limit_enabled=sec_enabled), tempfile.TemporaryDirectory() as tmp:
                ws = _build_large_dovetail_workspace(Path(tmp), secondary_limit_enabled=sec_enabled)
                root = ws["root"]
                outputs = {}
                for label, kwargs in (
                    ("serial", {"threads": 1}),
                    ("parallel", {"threads": 4}),
                    ("default_compat", {}),
                ):
                    tdir = root / f"tmp_{label}"
                    tdir.mkdir()
                    auth = ws["make_authorization"]()
                    paths, events, evidence = rs.stage0_dovetails(
                        root, tdir, "run-parity", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth, **kwargs
                    )
                    witnesses = {
                        p.relative_to(tdir).as_posix(): p.read_bytes()
                        for p in sorted((tdir / "dovetail").rglob("witness.json"))
                    }
                    masks_bytes = (tdir / "suppressed_overlap_intervals.json").read_bytes()
                    outputs[label] = (paths, events, evidence, witnesses, masks_bytes)

                self.assertEqual(len(outputs["serial"][1]), 4)
                for label in ("parallel", "default_compat"):
                    self.assertEqual(outputs[label], outputs["serial"], label)

                # Also verify late_dovetails without threads kwarg works cleanly (backward compat).
                tdir_late = root / "tmp_late"
                tdir_late.mkdir()
                (root / "grt/evidence/step1").mkdir(parents=True, exist_ok=True)
                (root / "grt/evidence/step1/events.jsonl").write_text("", encoding="utf-8")
                late_paths = {
                    chrom: [
                        dict(seg, origin_object_ids=[g["object_id"]])
                        if seg["segment_kind"] == "gap"
                        and (g := next((x for x in ws["gaps"] if x["chr"] == chrom and x["start0"] == pos), None))
                        else dict(seg)
                        for pos, seg in zip(
                            [sum(s["length"] for s in path[:i]) for i in range(len(path))],
                            path,
                        )
                    ]
                    for chrom, path in ws["q0_paths"].items()
                }
                ev_late, _ = rs.late_dovetails(
                    root, tdir_late, "run-late", late_paths, ws["q0_paths"], ws["gaps"], set(),
                    ws["sources"], ws["minimap"], ws["make_authorization"](),
                )
                self.assertEqual(len(ev_late), 4)

    def test_unified_matrix_scan_matches_standalone_rival_and_self_scans_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp), min_large_bytes=4096)
            root = ws["root"]
            # Inject rich rival, self, self-contig (q==t), and trailing-space rows into chr1/chr2 matrix PAFs.
            chr1_self = root / "runs/chr_chr1/ds_a_vs_self/result.paf"
            chr1_cross = root / "runs/chr_chr1/ds_a_vs_ds_b/result.paf"
            chr1_self.write_text(
                "a1\t13000\t0\t13000\t+\ta1\t13000\t0\t13000\t13000\t13000\t60\tcg:Z:13000M\n"
                "a1\t13000\t9000\t13000\t-\ta2\t16000\t0\t4000\t3999\t4000\t60\tcg:Z:4000M   \n"
                "a1\t13000\t1000\t3000\t+\tother_a\t5000\t0\t2000\t2000\t2000\t60\tcg:Z:2000M\n"
                "short\tline\n",
                encoding="utf-8",
            )
            chr1_cross.write_text(
                "a2\t16000\t0\t3000\t+\tb1\t13000\t0\t3000\t3000\t3000\t60\tcg:Z:3000M\n"
                "other_a\t5000\t0\t2000\t+\tb2\t16000\t0\t2000\t2000\t2000\t60\tcg:Z:2000M\n",
                encoding="utf-8",
            )
            # Re-bind matrix manifest hashes for modified small PAFs.
            ev_path = root / "metadata/grt_q0_evidence.json"
            ev_doc = json.loads(ev_path.read_text(encoding="utf-8"))
            for item in ev_doc["inputs"]:
                p = root / item["path"]
                item["size"] = p.stat().st_size
                item["sha256"] = lgz_common.sha256_file(p)
            ev_path.write_text(json.dumps(ev_doc) + "\n", encoding="utf-8")
            matrix = {root / r["path"]: r["sha256"] for r in ev_doc["inputs"]}

            endpoints = {
                "chr1": {("ds_a", "a1"), ("ds_a", "a2")},
                "chr2": {("ds_b", "b1"), ("ds_b", "b2")},
            }
            wanted_pairs = {
                ("chr1", "ds_a"): {frozenset(("a1", "a2"))},
                ("chr2", "ds_b"): {frozenset(("b1", "b2"))},
            }
            u_incident, u_pairs, u_routes = rs._scan_matrix_evidence(
                root, matrix, endpoints, wanted_pairs, threads=4
            )
            s_incident = rs.rival_pair_index(root, matrix, endpoints, threads=1)
            s_pairs, s_routes = rs.matrix_pairs(root, matrix, wanted_pairs, threads=1)

            self.assertEqual(dict(u_incident), dict(s_incident))
            self.assertEqual(dict(u_pairs), dict(s_pairs))
            self.assertEqual(u_routes, s_routes)
            # Trailing spaces stripped identically by .rstrip()
            self.assertFalse(u_pairs["chr1", "ds_a", frozenset(("a1", "a2"))][0].endswith(" "))

    def test_lazy_reference_fasta_parity_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa = root / "ref.fa"
            seqs = [
                ("chr1", dna(5000, 11).lower()),
                ("chr2", dna(7123, 22)),
            ]
            fai = _write_wrapped_fasta_with_fai(fa, seqs, width=60)
            eager = dict(lgz_common.read_fasta(fa))

            lazy = rs._open_reference_fasta(fa, fai_path=fai, min_bytes=0)
            self.assertIsInstance(lazy, rs._LazyReferenceFasta)
            self.assertEqual(list(lazy), ["chr1", "chr2"])
            for name, expected in eager.items():
                view = lazy[name]
                self.assertEqual(len(view), len(expected))
                self.assertEqual(view[0:100], expected[0:100])
                self.assertEqual(view[59:181], expected[59:181])
                self.assertEqual(view[-50:], expected[-50:])
                self.assertEqual(view[120:60:-1], expected[120:60:-1])
                self.assertEqual(view[::-1][:40], expected[::-1][:40])
                self.assertEqual(view[42], expected[42])
                self.assertEqual(view[-1], expected[-1])
                self.assertIsNone(view._full)
                needle = expected[1000:1031]
                self.assertEqual(view.find(needle), expected.find(needle))
                self.assertIn(needle, view)
                self.assertIsNotNone(view._full)

            # LocusEvidence.reference_bases works with _LazyReferenceFasta, dict[str, str], and dict[str, int].
            locus = object.__new__(dap.LocusEvidence)
            locus.reference = lazy
            self.assertEqual(locus.reference_bases(), sum(len(s) for _, s in seqs))
            locus.reference = {"chr1": 5000, "chr2": 7123}
            self.assertEqual(locus.reference_bases(), 12123)
            locus.reference = eager
            self.assertEqual(locus.reference_bases(), 12123)

            # Corrupted/stale FAI falls back cleanly to eager dict(read_fasta).
            fai.write_text("chr1\t999999\t6\t60\t61\n", encoding="utf-8")
            fallback = rs._open_reference_fasta(fa, fai_path=fai, min_bytes=0)
            self.assertIsInstance(fallback, dict)
            self.assertEqual(fallback, eager)

            # Missing FAI falls back cleanly to eager dict(read_fasta).
            fai.unlink()
            fallback2 = rs._open_reference_fasta(fa, min_bytes=0)
            self.assertIsInstance(fallback2, dict)
            self.assertEqual(fallback2, eager)

    def test_parallel_bounded_pair_records_runs_concurrently_and_skips_pool_for_single_thread(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp), min_large_bytes=4096)
            root = ws["root"]
            real_bpr = rs.bounded_pair_records
            barrier = threading.Barrier(2, timeout=5.0)
            concurrent_hits = []
            lock = threading.Lock()

            def wrapped_bpr(*args, **kwargs):
                with lock:
                    idx = len(concurrent_hits)
                    concurrent_hits.append(threading.get_ident())
                if idx < 2:
                    barrier.wait()
                return real_bpr(*args, **kwargs)

            tdir = root / "tmp_conc"
            tdir.mkdir()
            with mock.patch.object(rs, "bounded_pair_records", side_effect=wrapped_bpr):
                _, events, _ = rs.stage0_dovetails(
                    root, tdir, "run-conc", ws["q0_paths"], ws["gaps"], ws["sources"],
                    ws["minimap"], ws["make_authorization"](), threads=4,
                )
            self.assertEqual(len(events), 4)
            # 3 candidates needed bounded_pair_records; at least 2 ran concurrently across distinct threads.
            self.assertEqual(len(concurrent_hits), 3)
            self.assertGreaterEqual(len(set(concurrent_hits)), 2)

            # With threads=1, ThreadPoolExecutor must NOT be created at all!
            tdir_serial = root / "tmp_serial_nopool"
            tdir_serial.mkdir()
            with mock.patch.object(rs, "ThreadPoolExecutor", side_effect=AssertionError("pool used at threads=1")):
                _, events_s, _ = rs.stage0_dovetails(
                    root, tdir_serial, "run-s", ws["q0_paths"], ws["gaps"], ws["sources"],
                    ws["minimap"], ws["make_authorization"](), threads=1,
                )
            self.assertEqual(len(events_s), 4)

    def test_binary_scanners_preserve_rival_veto_from_cross_matrix_and_vs_ref(self):
        # 1. Inject a competing cross-matrix incident hit on chr1 (ds_a a1 vs ds_b b1) -> vetoes a1<->a2!
        with self.subTest(rival_source="cross_matrix"), tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp), min_large_bytes=4096)
            root = ws["root"]
            # Give ds_b a rival contig matching a1[9000:13000] identically!
            rival_seq = ws["sources"]["ds_a", "a1"][9000:13000]
            ws["sources"]["ds_b", "rival_b"] = rival_seq
            chr1_cross = root / "runs/chr_chr1/ds_a_vs_ds_b/result.paf"
            with chr1_cross.open("a", encoding="utf-8") as handle:
                handle.write("a1\t13000\t9000\t13000\t+\trival_b\t4000\t0\t4000\t4000\t4000\t60\tcg:Z:4000M\n")
            # Re-seal matrix manifest and donor_freeze for modified cross PAF.
            ev_path = root / "metadata/grt_q0_evidence.json"
            ev_doc = json.loads(ev_path.read_text(encoding="utf-8"))
            for item in ev_doc["inputs"]:
                p = root / item["path"]
                item["size"] = p.stat().st_size
                item["sha256"] = lgz_common.sha256_file(p)
            ev_path.write_text(json.dumps(ev_doc) + "\n", encoding="utf-8")
            cp_path = root / "grt/checkpoints/donor_freeze.json"
            cp_doc = json.loads(cp_path.read_text(encoding="utf-8"))
            cp_doc["fingerprint_payload"]["repair_matrix_manifest_sha256"] = lgz_common.sha256_file(ev_path)
            cp_path.write_text(json.dumps(cp_doc) + "\n", encoding="utf-8")

            t1, t4 = root / "t1", root / "t4"
            t1.mkdir(); t4.mkdir()
            _, ev1, _ = rs.stage0_dovetails(
                root, t1, "r", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], ws["make_authorization"](), threads=1
            )
            _, ev4, _ = rs.stage0_dovetails(
                root, t4, "r", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], ws["make_authorization"](), threads=4
            )
            self.assertEqual(len(ev1), 3)  # a1<->a2 vetoed by cross-matrix rival; other 3 accepted!
            for out in (t1, t4):
                self.assertEqual(json.loads((out / "dovetail_diagnostics.json").read_bytes())["rival"], 1)
            self.assertEqual(ev1, ev4)

        # 2. Inject a competing vs_ref placement from ds_b spanning chr1[7000:15000] -> vetoes a1<->a2!
        with self.subTest(rival_source="vs_ref_placement"), tempfile.TemporaryDirectory() as tmp:
            ws = _build_large_dovetail_workspace(Path(tmp), min_large_bytes=4096)
            root = ws["root"]
            ref_chr1 = dict(lgz_common.read_fasta(ws["ref_fa"]))["chr1"]
            ws["sources"]["ds_b", "rival_ref"] = ref_chr1[7000:15000]
            ds_b_paf = root / "runs/ds_b_vs_ref/result.paf"
            with ds_b_paf.open("a", encoding="utf-8") as handle:
                handle.write(f"rival_ref\t8000\t0\t8000\t+\tchr1\t{len(ref_chr1)}\t7000\t15000\t8000\t8000\t60\tcg:Z:8000M\n")
            cp_path = root / "grt/checkpoints/donor_freeze.json"
            cp_doc = json.loads(cp_path.read_text(encoding="utf-8"))
            new_sha = lgz_common.sha256_file(ds_b_paf)
            for item in cp_doc["fingerprint_payload"]["inputs"]:
                if item["path"] == "runs/ds_b_vs_ref/result.paf":
                    item["sha256"] = new_sha
            cp_doc["input_stamps"]["runs/ds_b_vs_ref/result.paf"] = rv.file_stat_stamp(ds_b_paf)
            cp_path.write_text(json.dumps(cp_doc) + "\n", encoding="utf-8")
            # Rebuild authorization with updated inputs digest
            auth1 = ws["make_authorization"]()
            auth4 = ws["make_authorization"]()
            t1, t4 = root / "t1", root / "t4"
            t1.mkdir(); t4.mkdir()
            _, ev1, _ = rs.stage0_dovetails(
                root, t1, "r", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth1, threads=1
            )
            _, ev4, _ = rs.stage0_dovetails(
                root, t4, "r", ws["q0_paths"], ws["gaps"], ws["sources"], ws["minimap"], auth4, threads=4
            )
            self.assertEqual(len(ev1), 3)  # a1<->a2 vetoed by vs_ref rival; other 3 accepted!
            for out in (t1, t4):
                self.assertEqual(json.loads((out / "dovetail_diagnostics.json").read_bytes())["rival"], 1)
            self.assertEqual(ev1, ev4)


if __name__ == "__main__":
    unittest.main()
