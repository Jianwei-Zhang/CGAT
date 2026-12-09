"""Bit-exactness, multicore determinism, cache reuse, and performance tests for reference_locality."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import random
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from collections import defaultdict
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from unittest import mock

from server.tests.locality_fixture import AXES, paf, write_paf
from server.tools.lgz_core import reference_locality as rl
from server.tools.lgz_core.q0_backbone_prepare import place_contig
from server.tools.workspace_layout import initialize_workspace, workspace_join

M = 1_000_000


def _naive_chain_blocks(rows):
    """Exact pre-optimization O(N*B) reference implementation of chain_blocks."""
    blocks = []
    by_target = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r[rl.T], r[rl.QS], r[rl.QE], r[rl.TS], r[rl.TE], r[rl.ST], r[rl.MQ])):
        by_target[row[rl.T]].append(row)
    for target in sorted(by_target):
        open_blocks = []
        for row in by_target[target]:
            best = None
            for block in open_blocks:
                jump = rl._compatible(block, row)
                if jump is not None:
                    key = (jump, -len(block.rows))
                    if best is None or key < best[0]:
                        best = (key, block)
            if best is None:
                block = rl._Block(target, row[rl.ST])
                block.add(row)
                open_blocks.append(block)
            else:
                best[1].add(row)
        blocks.extend(open_blocks)
    return blocks


def _naive_attach_window_rows(blocks, window_rows):
    """Exact pre-optimization reference implementation of attach_window_rows."""
    for row in sorted(window_rows, key=lambda r: (r[rl.T], r[rl.QS], r[rl.QE], r[rl.TS])):
        best = None
        for block in blocks:
            jump = rl._compatible(block, row)
            if jump is not None and (best is None or (jump, -len(block.rows)) < best[0]):
                best = ((jump, -len(block.rows)), block)
        if best is not None:
            best[1].add(row)


def _naive_intersection(a, b):
    i = j = 0
    out = []
    while i < len(a) and j < len(b):
        lo, hi = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if lo < hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_synthetic_polyploid_dataset(root: Path, *, num_moderate: int = 199, giant_trusted: int = 4000, giant_shadows: int = 16000):
    rng = random.Random(42)
    axes = [f"chr{i}{g}" for i in range(1, 8) for g in ("A", "B", "D")]
    lengths = {}
    lines = []
    for idx in range(num_moderate):
        q = f"ctg_{idx:04d}"
        n = 2 * M
        lengths[("ds", q)] = n
        primary = axes[idx % len(axes)]
        hom = axes[(idx + 7) % len(axes)]
        if idx % 15 == 0:
            # Split inter-chr chimera
            for j in range(50):
                qs = j * 20_000
                lines.append(paf(q, n, qs, qs + 19_500, "+", primary, 10 * M + qs, 10 * M + qs + 19_500, mq=60, de=0.002))
            for j in range(50, 100):
                qs = j * 20_000
                lines.append(paf(q, n, qs, qs + 19_500, "+", hom, 20 * M + qs, 20 * M + qs + 19_500, mq=60, de=0.002))
        else:
            for j in range(95):
                qs = j * 20_000
                lines.append(paf(q, n, qs, qs + 19_500, "+", primary, 10 * M + qs, 10 * M + qs + 19_500, mq=60, de=0.002))
                lines.append(paf(q, n, qs, qs + 19_500, "+", hom, 10 * M + qs, 10 * M + qs + 19_500, mq=0, tp="S", de=0.03))
            # Add windowed extension rows
            for j in range(95, 100):
                qs = j * 20_000
                lines.append(paf(q, n, qs, qs + 19_500, "+", primary, 10 * M + qs, 10 * M + qs + 19_500, mq=255, window=True, de=0.002))
        for _ in range(300):
            qs = rng.randrange(0, n - 5000)
            t = rng.choice(axes)
            ts = rng.randrange(0, 490 * M)
            st = rng.choice("+-")
            lines.append(paf(q, n, qs, qs + 4000, st, t, ts, ts + 4000, mq=0, tp="S", de=0.015))

    # Giant repeat-rich contig
    q = "ctg_giant"
    n = 20 * M
    lengths[("ds", q)] = n
    for j in range(giant_trusted):
        qs = j * 5_000
        lines.append(paf(q, n, qs, qs + 4800, "+", "chr3B", 50 * M + qs, 50 * M + qs + 4800, mq=60, de=0.001))
    for _ in range(giant_shadows):
        qs = rng.randrange(0, n - 5000)
        t = rng.choice(axes)
        ts = rng.randrange(0, 490 * M)
        st = rng.choice("+-")
        lines.append(paf(q, n, qs, qs + 4000, st, t, ts, ts + 4000, mq=0, tp="S", de=0.012))

    # Add a few unaligned contigs
    for idx in range(5):
        lengths[("ds", f"ctg_unaligned_{idx}")] = 500_000

    paf_path = write_paf(root / "polyploid.paf", lines)
    return paf_path, lengths, axes, len(lines)


def _setup_workspace(root: Path, *, layout_v2: bool = True, multipart: bool = False):
    if layout_v2:
        initialize_workspace(root)
    axes = ["chr1A", "chr1B", "chr2A", "chr3B"]
    ref_fa = workspace_join(root, "data/reference/ref.fa")
    ref_fa.parent.mkdir(parents=True, exist_ok=True)
    ref_lines = []
    fai_lines = []
    offset = 0
    for chrom in axes:
        seq = "A" * 1000
        ref_lines.append(f">{chrom}\n{seq}\n")
        header_len = len(chrom) + 2
        fai_lines.append(f"{chrom}\t1000\t{offset + header_len}\t1000\t1001\n")
        offset += header_len + 1001
    ref_fa.write_text("".join(ref_lines), encoding="utf-8")
    # Make .fai report huge sizes when multipart is requested without writing giant FASTA
    if multipart:
        fai_lines = [f"{chrom}\t4000000000\t0\t1000\t1001\n" for chrom in axes]
    ref_fa.with_name(ref_fa.name + ".fai").write_text("".join(fai_lines), encoding="utf-8")

    meta_dir = workspace_join(root, "metadata")
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "reference.tsv").write_text(
        "reference_name\tfasta_relpath\tfai_relpath\nref\tdata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
        encoding="utf-8",
    )

    run_dir = workspace_join(root, "runs/ds_vs_ref")
    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = run_dir / "command.sh"
    rel_ref = os.path.relpath(ref_fa, run_dir)
    cmd.write_text(
        f"#!/usr/bin/env bash\nminimap2 -c -x asm10 {rel_ref} ds.fa > result.paf\n",
        encoding="utf-8",
    )

    lengths = {
        ("ds", "c_unique"): M,
        ("ds", "c_chimera"): 2 * M,
        ("ds", "c_tie"): M,
        ("ds", "c_shadow"): M,
        ("ds", "c_unaligned"): M,
    }
    paf_lines = [
        paf("c_unique", M, 0, M, "+", "chr1A", 0, M, mq=60, de=0.001),
        paf("c_chimera", 2 * M, 0, 1_300_000, "+", "chr1A", 0, 1_300_000, mq=60, de=0.002),
        paf("c_chimera", 2 * M, 1_300_000, 2 * M, "+", "chr2A", 2 * M, 2_700_000, mq=60, de=0.002),
        paf("c_tie", M, 0, M, "+", "chr1A", 0, M, mq=60, de=0.001),
        paf("c_tie", M, 0, M, "+", "chr1B", 0, M, mq=60, de=0.004),
        paf("c_shadow", M, 0, M, "+", "chr3B", 0, M, mq=60, de=0.001),
        paf("c_shadow", M, 0, M, "+", "chr1B", 0, M, mq=0, tp="S", de=0.001),
    ]
    paf_path = write_paf(run_dir / "result.paf", paf_lines)
    inputs = [
        {"path": "runs/ds_vs_ref/result.paf", "sha256": _sha256_file(paf_path)},
        {"path": "runs/ds_vs_ref/command.sh", "sha256": _sha256_file(cmd)},
    ]
    return lengths, axes, inputs, paf_path


class AlgorithmicParityTests(unittest.TestCase):
    def test_chain_blocks_and_window_attach_bit_exact_fuzz(self):
        """Fuzz bucketed chain_blocks & attach_window_rows against naive O(N*B) reference."""
        rng = random.Random(2026)
        targets = ["chr1A", "chr1B", "chr2A"]
        for trial in range(25):
            native = []
            window = []
            # Generate enough scattered blocks (> 40) to cross _CHAIN_BUCKET_THRESHOLD,
            # including negative diagonals, strand flips, tagged inversions, and exact jump ties.
            for _ in range(120):
                t = rng.choice(targets)
                st = rng.choice("+-")
                qs = rng.randrange(0, 5 * M)
                ql = rng.randrange(500, 200_000)
                qe = qs + ql
                ts = rng.randrange(0, 60 * M)
                te = ts + ql + rng.randrange(-400, 400)
                if te <= ts:
                    te = ts + 100
                inv = rng.random() < 0.12
                row = (qs, qe, st, t, ts, te, 60, False, inv, ql, rng.randrange(900_000, 1_000_000))
                native.append(row)
                # Also add a few collinear follow-ups to force frontier updates & bucket moves
                if rng.random() < 0.35:
                    qs2 = qe + rng.randrange(-50_000, 500_000)
                    if qs2 < 0:
                        qs2 = 0
                    qe2 = qs2 + rng.randrange(1000, 100_000)
                    qgap = qs2 - qe
                    if st == "+":
                        ts2 = max(0, te + qgap + rng.randrange(-1_200_000, 1_200_000))
                        te2 = ts2 + (qe2 - qs2)
                    else:
                        te2 = max(1000, ts - qgap + rng.randrange(-1_200_000, 1_200_000))
                        ts2 = max(0, te2 - (qe2 - qs2))
                    native.append((qs2, qe2, st, t, ts2, te2, 60, False, rng.random() < 0.1, qe2 - qs2, 995_000))
            for _ in range(40):
                t = rng.choice(targets)
                st = rng.choice("+-")
                qs = rng.randrange(0, 5 * M)
                qe = qs + rng.randrange(1000, 100_000)
                ts = rng.randrange(0, 60 * M)
                te = ts + (qe - qs)
                window.append((qs, qe, st, t, ts, te, 255, True, rng.random() < 0.1, qe - qs, 990_000))

            expected_blocks = _naive_chain_blocks(native)
            actual_blocks = rl.chain_blocks(native)
            self.assertEqual(
                [(b.t, b.strand, b.rows, b.frontier) for b in actual_blocks],
                [(b.t, b.strand, b.rows, b.frontier) for b in expected_blocks],
                f"chain_blocks mismatch on trial {trial}",
            )

            _naive_attach_window_rows(expected_blocks, window)
            rl.attach_window_rows(actual_blocks, window)
            self.assertEqual(
                [(b.t, b.strand, b.rows, b.frontier) for b in actual_blocks],
                [(b.t, b.strand, b.rows, b.frontier) for b in expected_blocks],
                f"attach_window_rows mismatch on trial {trial}",
            )

    def test_intersection_and_intersect_bp_parity(self):
        rng = random.Random(99)
        for trial in range(100):
            na = rng.choice([0, 1, 2, 15, 40])
            nb = rng.choice([0, 1, 2, 15, 40])
            a = rl.merged((s, s + rng.randrange(1, 500)) for s in (rng.randrange(0, 5000) for _ in range(na)))
            b = rl.merged((s, s + rng.randrange(1, 500)) for s in (rng.randrange(0, 5000) for _ in range(nb)))
            expected = _naive_intersection(a, b)
            self.assertEqual(rl._intersection(a, b), expected, trial)
            self.assertEqual(rl._intersect_bp(a, b), sum(hi - lo for lo, hi in expected), trial)

    def test_mount_targets_matches_place_contig_with_cuts_and_ties(self):
        rng = random.Random(77)
        for trial in range(150):
            n = rng.randrange(20_000, 500_000)
            rows = []
            for _ in range(rng.randrange(0, 12)):
                a = rng.randrange(0, n - 500)
                b = rng.randrange(a + 200, min(n, a + 300_000) + 1)
                rows.append((
                    a, b, rng.choice("+-"), rng.choice(["chr1", "chr2", "chr3"]),
                    rng.randrange(0, 10 * M), 0, rng.choice([0, 5, 10, 60, 255]),
                    rng.random() < 0.25, False, b - a, 999_000,
                ))
            rows = [(r[0], r[1], r[2], r[3], r[4], r[4] + (r[1] - r[0]), r[6], r[7], r[8], r[9], r[10]) for r in rows]
            hits = [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]) for r in rows]
            expected = place_contig(hits, n)
            self.assertEqual(rl.mount_targets(rows, n), [expected[0]] if expected else [], trial)
            cuts = [(n // 2, n // 2)]
            expected_cut = set()
            for arm in rl.certified_arms(n, cuts):
                clipped = [(max(h[0], arm.start), min(h[1], arm.end), *h[2:]) for h in hits if max(h[0], arm.start) < min(h[1], arm.end)]
                loc = place_contig(clipped, arm.end - arm.start)
                if loc:
                    expected_cut.add(loc[0])
            self.assertEqual(rl.mount_targets(rows, n, cuts), sorted(expected_cut), trial)

    def test_paf_streaming_tags_crlf_and_digest(self):
        raw_lines = [
            "# comment line\r\n",
            "   \t \r\n",
            "q1\t1000\t0\t1000\t+\tchr1\t5000\t100\t1100\t990\t1000\t60\tde:f:0.01\ttp:A:P\r\n",
            "q2\t1000\t0\t1000\t+\tchr1\t5000\t100\t1100\t950\t1000\t60\tdv:f:0.02\ttp:A:I\r\n",
            # Invalid de:f: must NOT fall through to dv:f: (falls back to matches/block = 0.80)
            "q3\t1000\t0\t1000\t+\tchr1\t5000\t100\t1100\t800\t1000\t60\tde:f:bad\tdv:f:0.01\r\n",
            # zw:Z:gpm_window_ at first optional tag position
            "q4\t1000\t0\t1000\t+\tchr1\t5000\t100\t1100\t990\t1000\t255\tzw:Z:gpm_window_001\tde:f:0.005\r\n",
            # Exactly 12 columns (no optional tags) without trailing newline
            "q5\t1000\t0\t1000\t-\tchr1\t5000\t100\t1100\t900\t1000\t60",
        ]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tags.paf"
            p.write_bytes("".join(raw_lines).encode("utf-8"))
            lengths = {("ds", f"q{i}"): 1000 for i in range(1, 6)}
            digests = {}
            loc = rl.build_reference_locality({"ds": p}, lengths, {"chr1": 5000}, computed_digests_out=digests)
            self.assertEqual(digests["ds"], _sha256_file(p))
            self.assertEqual(loc.profiles[("ds", "q1")]["arms"][0]["identity_ppm"], 990_000)
            self.assertEqual(loc.profiles[("ds", "q2")]["arms"][0]["identity_ppm"], 980_000)
            self.assertEqual(loc.profiles[("ds", "q3")]["arms"][0]["identity_ppm"], 800_000)
            self.assertTrue(loc.profiles[("ds", "q4")]["arms"][0]["window_only"])
            self.assertEqual(loc.profiles[("ds", "q4")]["arms"][0]["identity_ppm"], 995_000)
            self.assertEqual(loc.profiles[("ds", "q5")]["arms"][0]["identity_ppm"], 900_000)

    def test_compete_equal_rank_tie_groups_n_arms_gt_16_bit_exact(self):
        """[P1-1] Exact tie-group order parity with c7169bd0 when n_arms > 16 and tie groups share min(_rank)."""
        qlen = 4 * M
        rows = [
            # A1 on chr1A: q_lo=0, q_hi=590_000, support=100_000, id=995_000
            (0, 10_000, "+", "chr1A", 1_000_000, 1_010_000, 60, False, False, 10_000, 995_000),
            (500_000, 590_000, "+", "chr1A", 1_500_000, 1_590_000, 60, False, False, 90_000, 995_000),
            # A2 on chr1A: q_lo=0, q_hi=290_000, support=100_000, id=995_000 (10kb overlap with A1 < 50kb)
            (0, 10_000, "+", "chr1A", 20_000_000, 20_010_000, 60, False, False, 10_000, 995_000),
            (200_000, 290_000, "+", "chr1A", 20_200_000, 20_290_000, 60, False, False, 90_000, 995_000),
            # B1 on chr1B ties with A1; B2 on chr2B ties with A2
            (500_000, 590_000, "+", "chr1B", 5_000_000, 5_090_000, 60, False, False, 90_000, 995_000),
            (200_000, 290_000, "+", "chr2B", 6_000_000, 6_090_000, 60, False, False, 90_000, 995_000),
        ]
        # Plus 13 disjoint 60 kb arms -> n_arms = 17 > 16
        for idx in range(13):
            qs = 700_000 + idx * 200_000
            qe = qs + 60_000
            t = f"chr{idx + 3}A"
            rows.append((qs, qe, "+", t, 1_000_000, 1_060_000, 60, False, False, 60_000, 995_000))

        profile = rl.classify_contig("ds", "q_p1_1", qlen, rows, multipart=False)
        self.assertEqual(len(profile.arms), 17)
        self.assertEqual(
            [locus["chrs"] for locus in profile.loci[:2]],
            [["chr1A", "chr1B"], ["chr1A", "chr2B"]],
        )

        # Also compare full document + canonical digest against the exact c7169bd0 unsorted-pair _compete
        def _baseline_compete(arms, shadows, multipart):
            margin = int(rl.COMP_ID_MARGIN * rl.PPM)
            ties = []
            for i, a in enumerate(arms):
                for b in arms[i + 1:]:
                    if a.t == b.t:
                        continue
                    shared = rl._intersect_bp(a.intervals, b.intervals)
                    if shared <= 0 or shared < rl.CO_MAPPING_OVERLAP * min(a.support, b.support):
                        continue
                    region = rl._intersection(a.intervals, b.intervals)
                    ida = rl._arm_identity_in_region(a, region)
                    idb = rl._arm_identity_in_region(b, region)
                    if ida - idb > margin:
                        b.status = "beaten"
                    elif idb - ida > margin:
                        a.status = "beaten"
                    else:
                        ties.append((a, b))
            groups = []
            parent = {}

            def find(x):
                while parent.get(x, x) != x:
                    x = parent[x]
                return x

            for a, b in ties:
                if a.status == "survivor" and b.status == "survivor":
                    parent[find(id(b))] = find(id(a))
            members = defaultdict(list)
            for a, b in ties:
                for x in (a, b):
                    if x.status == "survivor":
                        members[find(id(x))].append(x)
            for root in sorted(members, key=lambda r: min(rl._rank(x) for x in members[r])):
                uniq = sorted({id(x): x for x in members[root]}.values(), key=rl._rank)
                if len({x.t for x in uniq}) > 1:
                    for x in uniq:
                        x.tie_group = len(groups)
                    groups.append(uniq)
            return groups

        with mock.patch.object(rl, "_compete", side_effect=_baseline_compete):
            baseline_profile = rl.classify_contig("ds", "q_p1_1", qlen, rows, multipart=False)

        axes = sorted({r[rl.T] for r in rows})
        loc_new = rl.ReferenceLocality(rl.build_document({("ds", "q_p1_1"): profile.doc()}, axes, {}))
        loc_old = rl.ReferenceLocality(rl.build_document({("ds", "q_p1_1"): baseline_profile.doc()}, axes, {}))
        self.assertEqual(loc_new.payload, loc_old.payload)
        self.assertEqual(loc_new.digest, loc_old.digest)

    def test_arm_zero_width_single_row_identity_is_zero(self):
        """[P2-3] Zero-width 1-row synthetic block matches c7169bd0 identity == 0."""
        blk = rl._Block("chr1A", "+")
        blk.add((100, 100, "+", "chr1A", 500, 500, 60, False, False, 0, 995_000))
        arm = rl._arm(blk)
        self.assertEqual(arm.support, 0)
        self.assertEqual(arm.identity, 0)


class ParallelAndPerfTests(unittest.TestCase):
    def test_resolve_workers_respects_args_affinity_and_safe_default(self):
        """[P1-3] Clamp explicit threads by sched_getaffinity and default threads=None to 1."""
        with mock.patch.object(rl, "_available_cpus", return_value=8):
            self.assertEqual(rl._resolve_workers(1), 1)
            self.assertEqual(rl._resolve_workers(4), 4)
            self.assertEqual(rl._resolve_workers(999), 8)
        with mock.patch.object(rl, "_available_cpus", return_value=2):
            self.assertEqual(rl._resolve_workers(8), 2)
            self.assertEqual(rl._resolve_workers(999), 2)
        with mock.patch.object(rl, "_available_cpus", return_value=32):
            self.assertEqual(rl._resolve_workers(999), rl.MAX_WORKERS)
        # When threads is None and GPM_TASK_THREADS / GPM_RUN_THREADS are unset, MUST return 1
        # even if OMP_NUM_THREADS is set.
        clean_env = {k: v for k, v in os.environ.items() if k not in ("GPM_TASK_THREADS", "GPM_RUN_THREADS")}
        clean_env["OMP_NUM_THREADS"] = "16"
        with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(rl, "_available_cpus", return_value=16):
            self.assertEqual(rl._resolve_workers(None), 1)
        with mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "6"}, clear=True), mock.patch.object(
            rl, "_available_cpus", return_value=4
        ):
            self.assertEqual(rl._resolve_workers(None), 4)
        with mock.patch.dict(os.environ, {**clean_env, "GPM_RUN_THREADS": "3"}, clear=True), mock.patch.object(
            rl, "_available_cpus", return_value=8
        ):
            self.assertEqual(rl._resolve_workers(None), 3)

    def test_spawn_context_headroom_cap_and_broken_pool_fallback(self):
        """[P0-1] Verify PARALLEL_MIN_ROWS=100k, spawn context, headroom cap, and clean BrokenProcessPool/OSError fallback."""
        self.assertEqual(rl.PARALLEL_MIN_ROWS, 100_000)

        # Headroom cap behavior
        with mock.patch("server.tools.lgz_core.job_headroom.live_headroom", return_value=(300 << 20, "cgroup")):
            self.assertEqual(rl._headroom_worker_cap(8), 1)
        with mock.patch("server.tools.lgz_core.job_headroom.live_headroom", return_value=(768 << 20, "cgroup")):
            self.assertEqual(rl._headroom_worker_cap(8), 3)
        with mock.patch("server.tools.lgz_core.job_headroom.live_headroom", return_value=(None, "unknown")), mock.patch.dict(
            os.environ, {"CCS_JOB_ID": "12345"}, clear=False
        ):
            self.assertEqual(rl._headroom_worker_cap(8), 1)

        # Build a lightweight synthetic dataset with >= 100k rows across 10 contigs
        expected = {f"c{i}": 100_000 for i in range(10)}
        base_rows = {
            f"c{i}": [
                (0, 50_000, "+", "chr1A", 0, 50_000, 60, False, False, 50_000, 995_000)
                for _ in range(10_000)
            ]
            for i in range(10)
        }
        serial_expected = rl._classify_dataset_contigs(
            "ds", expected, {k: list(v) for k, v in base_rows.items()}, False, {}, workers=1
        )

        # 1. Low headroom (< 2 workers) must run serially with zero ProcessPoolExecutor creation
        with mock.patch.object(rl, "_headroom_worker_cap", return_value=1), mock.patch.object(
            rl, "ProcessPoolExecutor", side_effect=AssertionError("pool must not start under low headroom")
        ):
            res_low = rl._classify_dataset_contigs(
                "ds", expected, {k: list(v) for k, v in base_rows.items()}, False, {}, workers=4
            )
        self.assertEqual(res_low, serial_expected)

        # 2. BrokenProcessPool / OSError mid-run must kill+join live procs and finish remaining contigs serially
        for exc_cls in (BrokenProcessPool, OSError):
            fake_proc = mock.MagicMock()
            fake_proc.is_alive.return_value = True
            seen_ctx = []

            class FailingExecutor:
                def __init__(self, *, max_workers, mp_context):
                    seen_ctx.append(mp_context)
                    self._processes = {1: fake_proc}
                    self.shutdown_called = False

                def map(self, fn, batches):
                    # Yield first batch then crash
                    yield fn(batches[0])
                    raise exc_cls("simulated worker crash")

                def shutdown(self, wait=True, cancel_futures=False):
                    self.shutdown_called = True

            with mock.patch.object(rl, "_headroom_worker_cap", return_value=4), mock.patch.object(
                rl, "ProcessPoolExecutor", FailingExecutor
            ):
                res_fallback = rl._classify_dataset_contigs(
                    "ds", expected, {k: list(v) for k, v in base_rows.items()}, False, {}, workers=4
                )
            self.assertEqual(res_fallback, serial_expected)
            self.assertEqual(len(seen_ctx), 1)
            self.assertEqual(seen_ctx[0].get_start_method(), "spawn")
            fake_proc.kill.assert_called_once()
            fake_proc.join.assert_called_once()

    def test_assign_chr_groups_is_spawn_import_safe(self):
        """[P1-4] Importing assign_chr_groups.py (as package or __mp_main__) has zero side effects."""
        import importlib

        tool_path = Path(__file__).resolve().parents[1] / "tools" / "assign_chr_groups.py"
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GPM_FAST_")}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            mod = importlib.import_module("server.tools.assign_chr_groups")
            self.assertTrue(callable(mod.main))
            with mock.patch.object(sys, "path", [str(tool_path.parent), *sys.path]):
                ns = runpy.run_path(str(tool_path), run_name="__mp_main__")
        self.assertIn("main", ns)
        self.assertTrue(callable(ns["main"]))
        self.assertIn("write_self_batch_scripts", ns)
        self.assertIn("resolve_assignment_policy", ns)

    def test_polyploid_stress_serial_vs_parallel_bit_exact_and_fast(self):
        with tempfile.TemporaryDirectory() as d:
            paf_path, lengths, axes, n_rows = _build_synthetic_polyploid_dataset(Path(d))
            self.assertGreaterEqual(n_rows, 100_000)
            scope = rl._scope("server_alignment", "asm10", 50, 2, "1G")
            cuts = {("ds", "ctg_0000"): [(M, M)], ("ds", "ctg_0015"): [(M, M)]}

            t0 = time.perf_counter()
            serial = rl.build_reference_locality(
                {"ds": paf_path}, lengths, axes, scopes={"ds": scope}, cuts=cuts, threads=1,
            )
            dt_serial = time.perf_counter() - t0

            t1 = time.perf_counter()
            parallel = rl.build_reference_locality(
                {"ds": paf_path}, lengths, axes, scopes={"ds": scope}, cuts=cuts, threads=4,
            )
            dt_parallel = time.perf_counter() - t1

            self.assertEqual(serial.payload, parallel.payload)
            self.assertEqual(serial.digest, parallel.digest)
            self.assertEqual(len(serial.profiles), len(lengths))
            # Optimized kernel handles 120k polyploid rows in well under 10s (vs ~22s baseline).
            self.assertLess(dt_serial, 10.0)
            self.assertLess(dt_parallel, 10.0)


class CacheReuseTests(unittest.TestCase):
    def test_cache_hit_and_incremental_cuts_bit_exact(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            lengths, axes, inputs, _paf_path = _setup_workspace(root, layout_v2=True)
            sorted_axes = sorted(axes)
            reordered_axes = list(reversed(sorted_axes))

            # Cold build populates cache
            cold = rl.workspace_locality(root, lengths, sorted_axes, inputs, threads=1)
            cache_file = rl.locality_cache_path(root)
            self.assertTrue(cache_file.is_file())
            self.assertIn(".runtime/cache/lgz/reference_locality.v1.json", cache_file.as_posix())

            # Warm cache hit (exact axes) must NOT invoke build_reference_locality
            with mock.patch.object(rl, "build_reference_locality", side_effect=AssertionError("should hit cache")):
                warm = rl.workspace_locality(root, lengths, sorted_axes, inputs, threads=1)
            self.assertEqual(warm.payload, cold.payload)
            self.assertEqual(warm.digest, cold.digest)

            # Warm cache hit with different axes ordering still hits cache and matches cold!
            with mock.patch.object(rl, "build_reference_locality", side_effect=AssertionError("should hit cache")):
                warm_reordered = rl.workspace_locality(root, lengths, reordered_axes, inputs, threads=1)
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                cold_reordered = rl.workspace_locality(root, lengths, reordered_axes, inputs, threads=1)
            self.assertEqual(warm_reordered.payload, cold_reordered.payload)
            self.assertEqual(warm_reordered.digest, cold_reordered.digest)

            # Incremental splice when cuts are non-empty on 1 contig
            cuts = {("ds", "c_chimera"): [(1_300_000, 1_300_000)]}
            with mock.patch.object(rl, "build_reference_locality", side_effect=AssertionError("should splice cache")):
                spliced = rl.workspace_locality(root, lengths, sorted_axes, inputs, cuts=cuts, threads=1)
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                cold_cuts = rl.workspace_locality(root, lengths, sorted_axes, inputs, cuts=cuts, threads=1)
            self.assertEqual(spliced.payload, cold_cuts.payload)
            self.assertEqual(spliced.digest, cold_cuts.digest)
            # Confirm the cut actually changed mount targets on c_chimera!
            self.assertEqual(cold.profiles[("ds", "c_chimera")]["mount"], ["chr1A"])
            self.assertEqual(spliced.profiles[("ds", "c_chimera")]["mount"], ["chr1A", "chr2A"])

    def test_cache_rejects_tamper_mismatch_symlink_and_strict_mode(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            lengths, axes, inputs, _paf_path = _setup_workspace(root, layout_v2=True)
            cold = rl.workspace_locality(root, lengths, axes, inputs, threads=1)
            cache_file = rl.locality_cache_path(root)
            original_bytes = cache_file.read_bytes()
            original_doc = json.loads(original_bytes)

            def assert_recomputes():
                calls = []
                real_build = rl.build_reference_locality

                def spy(*args, **kwargs):
                    calls.append(1)
                    return real_build(*args, **kwargs)

                with mock.patch.object(rl, "build_reference_locality", side_effect=spy):
                    result = rl.workspace_locality(root, lengths, axes, inputs, threads=1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(result.payload, cold.payload)

            # 1. Tampered payload inside locality_document
            tampered = json.loads(original_bytes)
            tampered["locality_document"]["contigs"][0]["cls"] = "unaligned"
            cache_file.write_text(json.dumps(tampered), encoding="utf-8")
            assert_recomputes()

            # 2. Kernel mismatch
            bad_kernel = json.loads(original_bytes)
            bad_kernel["kernel"] = "other_kernel"
            cache_file.write_text(json.dumps(bad_kernel), encoding="utf-8")
            assert_recomputes()

            # 3. Scope mismatch
            bad_scope = json.loads(original_bytes)
            bad_scope["datasets"]["ds"]["scope"]["multipart"] = True
            cache_file.write_text(json.dumps(bad_scope), encoding="utf-8")
            assert_recomputes()

            # 4. PAF digest mismatch
            bad_digest = json.loads(original_bytes)
            bad_digest["datasets"]["ds"]["paf_sha256"] = "0" * 64
            cache_file.write_text(json.dumps(bad_digest), encoding="utf-8")
            assert_recomputes()

            # 5. Corrupt JSON
            cache_file.write_text("{not valid json", encoding="utf-8")
            assert_recomputes()

            # 6. Symlink cache file MUST be rejected
            target = root / "outside_cache.json"
            target.write_bytes(original_bytes)
            cache_file.unlink()
            cache_file.symlink_to(target)
            assert_recomputes()
            # Ensure symlink was not overwritten
            self.assertTrue(cache_file.is_symlink())
            cache_file.unlink()

            # 7. CGAT_STRICT_VERIFY=1 never reads AND never writes cache
            cache_file.write_bytes(original_bytes)
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                assert_recomputes()
            cache_file.unlink()
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                strict_res = rl.workspace_locality(root, lengths, axes, inputs, threads=1)
            self.assertEqual(strict_res.payload, cold.payload)
            self.assertFalse(cache_file.exists())

    def test_assign_chr_groups_v2_populates_cache_for_workspace_locality(self):
        """End-to-end: assign_chr_groups.py --policy v2 writes cache reused by workspace_locality."""
        tool_path = Path(__file__).resolve().parents[1] / "tools" / "assign_chr_groups.py"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            initialize_workspace(root)
            meta = workspace_join(root, "metadata")
            meta.mkdir(parents=True, exist_ok=True)
            ref_fa = workspace_join(root, "data/reference/ref.fa")
            ref_fa.parent.mkdir(parents=True, exist_ok=True)
            ref_fa.write_text(">chr2\n" + "A" * 5000 + "\n>chr1\n" + "C" * 5000 + "\n", encoding="utf-8")
            ds_fa = workspace_join(root, "data/datasets/ds.fa")
            ds_fa.parent.mkdir(parents=True, exist_ok=True)
            ds_fa.write_text(">q1\n" + "A" * 2000 + "\n>q2\n" + "C" * 2000 + "\n", encoding="utf-8")

            (meta / "package.tsv").write_text(
                "chr_assignment_min_coverage_percent\tself_alignment_scope\n60\tnone\n",
                encoding="utf-8",
            )
            (meta / "reference.tsv").write_text(
                "reference_name\tfasta_relpath\nref\tdata/reference/ref.fa\n",
                encoding="utf-8",
            )
            (meta / "datasets.tsv").write_text(
                "dataset_name\tfasta_relpath\nds\tdata/datasets/ds.fa\n",
                encoding="utf-8",
            )

            run_dir = workspace_join(root, "runs/ds_vs_ref")
            run_dir.mkdir(parents=True, exist_ok=True)
            rel_ref = os.path.relpath(ref_fa, run_dir)
            cmd = run_dir / "command.sh"
            cmd.write_text(
                f"#!/usr/bin/env bash\nminimap2 -c -x asm10 {rel_ref} ds.fa > result.paf\n",
                encoding="utf-8",
            )
            paf_path = write_paf(
                run_dir / "result.paf",
                [
                    paf("q1", 2000, 0, 2000, "+", "chr2", 0, 2000, tl=5000, mq=60, de=0.001),
                    paf("q2", 2000, 0, 1200, "+", "chr1", 0, 1200, tl=5000, mq=60, de=0.002),
                    paf("q2", 2000, 1200, 2000, "+", "chr2", 2000, 2800, tl=5000, mq=60, de=0.002),
                ],
            )

            env = dict(os.environ)
            env.pop("CGAT_STRICT_VERIFY", None)
            env.update({
                "GPM_FAST_WORK_ROOT": str(root),
                "GPM_FAST_THREADS": "2",
                "GPM_FAST_MINIMAP_PRESET": "asm10",
                "GPM_FAST_SELF_MIN_CHAIN_SCORE": "100",
                "GPM_FAST_SELF_MINIMIZERS": "5",
                "PYTHONDONTWRITEBYTECODE": "1",
            })
            proc = subprocess.run(
                [sys.executable, str(tool_path), "--policy", "v2"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            cache_file = rl.locality_cache_path(root)
            self.assertTrue(cache_file.is_file())

            # Now workspace_locality (with sorted axes ["chr1", "chr2"] vs FASTA order ["chr2", "chr1"])
            # MUST hit the cache populated by assign_chr_groups.py!
            lengths = {("ds", "q1"): 2000, ("ds", "q2"): 2000}
            inputs = [
                {"path": "runs/ds_vs_ref/result.paf", "sha256": _sha256_file(paf_path)},
                {"path": "runs/ds_vs_ref/command.sh", "sha256": _sha256_file(cmd)},
            ]
            with mock.patch.object(rl, "build_reference_locality", side_effect=AssertionError("expected cache hit")):
                warm = rl.workspace_locality(root, lengths, ["chr1", "chr2"], inputs, threads=1)
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                strict = rl.workspace_locality(root, lengths, ["chr1", "chr2"], inputs, threads=1)
            self.assertEqual(warm.payload, strict.payload)
            self.assertEqual(warm.digest, strict.digest)

            # And incremental cut splice from assign_chr_groups's cache also hits and matches strict!
            cuts = {("ds", "q2"): [(1200, 1200)]}
            with mock.patch.object(rl, "build_reference_locality", side_effect=AssertionError("expected splice hit")):
                spliced = rl.workspace_locality(root, lengths, ["chr1", "chr2"], inputs, cuts=cuts, threads=1)
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                strict_cuts = rl.workspace_locality(root, lengths, ["chr1", "chr2"], inputs, cuts=cuts, threads=1)
            self.assertEqual(spliced.payload, strict_cuts.payload)
            self.assertEqual(spliced.digest, strict_cuts.digest)

    def test_workspace_locality_axes_none_and_corrupt_cuts_cache_overwrite(self):
        """[P2-1, P2-2, P2-3] Handle axes=None cleanly, overwrite corrupt/stale cache on cuts miss, and leave no tmp files."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            lengths, axes, inputs, _paf_path = _setup_workspace(root, layout_v2=True)
            cache_file = rl.locality_cache_path(root)

            # [P2-1] axes=None works end-to-end without TypeError
            loc_none = rl.workspace_locality(root, lengths, None, inputs, threads=1)
            self.assertEqual(loc_none.document["axes"], sorted(axes))
            self.assertIsNone(rl.write_locality_cache(root, loc_none, lengths, None, {"ds": "0" * 64}, {"ds": {}}))
            self.assertIsNone(rl._load_locality_cache(root, lengths, None, {}, {}, {}))

            # [P2-2] Corrupt cache on disk MUST be overwritten on workspace_locality(..., cuts=non_empty) miss
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text("{corrupt json", encoding="utf-8")
            cuts = {("ds", "c_chimera"): [(1_300_000, 1_300_000)]}
            first_cuts = rl.workspace_locality(root, lengths, axes, inputs, cuts=cuts, threads=1)
            # Second call with same cuts MUST now hit the overwritten cache!
            with mock.patch.object(rl, "build_reference_locality", side_effect=AssertionError("expected cache hit after overwrite")):
                second_cuts = rl.workspace_locality(root, lengths, axes, inputs, cuts=cuts, threads=1)
            self.assertEqual(first_cuts.payload, second_cuts.payload)
            self.assertEqual(first_cuts.digest, second_cuts.digest)

            # [P2-3] Atomic mkstemp leaves no temporary files behind
            leftover = [p.name for p in cache_file.parent.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftover, [])

            # Also verify a valid base cache (cuts == []) IS preserved when a cuts call misses due to different axes
            rl.workspace_locality(root, lengths, axes, inputs, cuts=None, threads=1)
            base_bytes = cache_file.read_bytes()
            sub_axes = ["chr1A", "chr2A"]
            rl.workspace_locality(root, lengths, sub_axes, inputs, cuts=cuts, threads=1)
            self.assertEqual(cache_file.read_bytes(), base_bytes)


if __name__ == "__main__":
    unittest.main()
