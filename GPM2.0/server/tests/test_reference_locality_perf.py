"""Bit-exactness, multicore determinism, cache reuse, and performance tests for reference_locality."""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from collections import defaultdict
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


class ParallelAndPerfTests(unittest.TestCase):
    def test_resolve_workers_respects_args_and_env(self):
        self.assertEqual(rl._resolve_workers(1), 1)
        self.assertEqual(rl._resolve_workers(4), 4)
        self.assertEqual(rl._resolve_workers(999), rl.MAX_WORKERS)
        with mock.patch.dict(os.environ, {"GPM_TASK_THREADS": "3"}, clear=False):
            self.assertLessEqual(rl._resolve_workers(None), 3)
            self.assertGreaterEqual(rl._resolve_workers(None), 1)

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


if __name__ == "__main__":
    unittest.main()
