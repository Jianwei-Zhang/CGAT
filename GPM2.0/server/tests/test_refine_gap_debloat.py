"""Focused unit tests for refine-gap de-bloat & speedup (Items G1-G3)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import refinement_degap_units as degap_units
import refinement_lr_units as lr_units
import refinement_native_checkpoint as native_checkpoint
import refinement_native_units as native_units
import refinement_path as rp
import refinement_publication as pub
from post_lgz_degap import digest as real_digest
from refinement_path import Edit, PathError
import refinement_recipes
from refinement_recipes import Invocation
from refinement_sources import FastaCatalog
from refinement_tools import fingerprint
from runtime_verification import FAST_STAT_MIN_BYTES, strict_audit
from workspace_layout import initialize_workspace


class _CountingMemoryCatalog:
    def __init__(self, root: Path, values: dict[tuple[str, str], str]):
        self.root = root
        self.values = {key: value.encode("ascii") for key, value in values.items()}
        self.fetch_counts: dict[tuple[str, str], int] = {}

    def length(self, dataset: str, contig: str) -> int:
        return len(self.values[dataset, contig])

    def fetch(self, dataset: str, contig: str, start: int, end: int) -> bytes:
        key = (dataset, contig)
        self.fetch_counts[key] = self.fetch_counts.get(key, 0) + 1
        return self.values[key][start:end]

    def manifest_rows(self, final_path: dict) -> list[dict]:
        rows = []
        for chrom in final_path["chromosomes"]:
            for seg in chrom["segments"]:
                src = seg.get("source")
                if src:
                    rows.append({"dataset": src["dataset"], "contig": src["contig"]})
        return rows

    def source_rows(self, keys) -> list[dict]:
        return [
            {
                "dataset": ds,
                "contig": ctg,
                "length": len(self.values[ds, ctg]),
                "fasta_path": f"data/{ds}.fa",
                "path_scope": "workspace",
                "origin": "test",
                "fasta_sha256": hashlib.sha256(self.values[ds, ctg]).hexdigest(),
            }
            for ds, ctg in sorted(keys)
            if (ds, ctg) in self.values
        ]

    def verify_unchanged(self) -> None:
        return None


def _make_source(dataset: str, contig: str, start: int, end: int, orientation: str = "+") -> dict:
    return {"dataset": dataset, "contig": contig, "start": start, "end": end, "orientation": orientation}


def _make_segment(sid: str, src: dict | None = None, length: int | None = None) -> dict:
    return {
        "segment_id": sid,
        "kind": "source" if src else "gap",
        "length": src["end"] - src["start"] + 1 if src else length,
        **({"source": src, "orientation": src["orientation"]} if src else {}),
    }


def _write_wrapped_fasta(path: Path, records: list[tuple[str, str]], width: int = 60) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        for name, seq in records:
            stream.write(b">" + name.encode("utf-8") + b"\n")
            raw = seq.encode("ascii")
            for idx in range(0, len(raw), width):
                stream.write(raw[idx:idx + width] + b"\n")


def _make_baseline(catalog, chr_segments: list[tuple[str, list[dict]]]) -> dict:
    chromosomes = []
    for name, segs in chr_segments:
        seq = b"".join(block for seg in segs for block in rp.segment_blocks(seg, catalog))
        chromosomes.append({
            "chr": name,
            "q4_length": len(seq),
            "q4_sha256": hashlib.sha256(seq).hexdigest(),
            "segments": segs,
        })
    return {
        "workflow": "gpm_grt_precomputed_v2",
        "schema_version": "1",
        "q4_relpath": "grt/q/q4.fa",
        "chromosomes": chromosomes,
    }


class G1PathAndPublicationDebloatTests(unittest.TestCase):
    def test_build_final_path_skips_hashing_untouched_chrs_large_genome_and_matches_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Untouched chr > 1 MiB (FAST_STAT_MIN_BYTES); edited chr small.
            big_a = "ACGT" * 150_000  # 600,000 bp
            big_b = "TGCA" * 150_000  # 600,000 bp
            small_l = "AAAA" * 500    # 2,000 bp
            small_r = "CCCC" * 500    # 2,000 bp
            patch_seq = "GGTTGGTT"
            catalog = _CountingMemoryCatalog(
                root,
                {
                    ("base", "u_a"): big_a,
                    ("base", "u_b"): big_b,
                    ("base", "e_l"): small_l,
                    ("base", "e_r"): small_r,
                    ("degap", "fill1"): patch_seq,
                },
            )
            base = _make_baseline(
                catalog,
                [
                    (
                        "chr_untouched",
                        [
                            _make_segment("u1", _make_source("base", "u_a", 1, len(big_a))),
                            _make_segment("ug", length=100),
                            _make_segment("u2", _make_source("base", "u_b", 1, len(big_b))),
                        ],
                    ),
                    (
                        "chr_edited",
                        [
                            _make_segment("e1", _make_source("base", "e_l", 1, len(small_l))),
                            _make_segment("eg", length=50),
                            _make_segment("e2", _make_source("base", "e_r", 1, len(small_r))),
                        ],
                    ),
                ],
            )
            gaps, _ = rp.inspect_baseline(base, catalog)
            edited_gap = [g for g in gaps if g.chromosome == "chr_edited"][0]
            edit = Edit(
                edit_id="edit-1",
                tool="degap",
                chromosome="chr_edited",
                start=edited_gap.start,
                end=edited_gap.end,
                replacement=_make_source("degap", "fill1", 1, len(patch_seq)),
                gap_ids=(edited_gap.gap_id,),
                native_job="native/job-1",
                evidence={"anchor_validation": "unit-test"},
            )

            # Default mode: untouched chromosome fetched only in inspect_baseline (1x), not in build_final_path loop.
            catalog.fetch_counts.clear()
            fast_final = rp.build_final_path(
                base, catalog, [edit], tool="degap",
                recipe_sha256="a" * 64, baseline_artifact_sha256="b" * 64,
            )
            fast_untouched_fetches = catalog.fetch_counts[("base", "u_a")]
            fast_edited_fetches = catalog.fetch_counts[("base", "e_l")]

            # Strict mode: untouched chromosome fetched in BOTH inspect_baseline and build_final_path loop (2x).
            catalog.fetch_counts.clear()
            with strict_audit():
                strict_final = rp.build_final_path(
                    base, catalog, [edit], tool="degap",
                    recipe_sha256="a" * 64, baseline_artifact_sha256="b" * 64,
                )
            strict_untouched_fetches = catalog.fetch_counts[("base", "u_a")]
            strict_edited_fetches = catalog.fetch_counts[("base", "e_l")]

            self.assertEqual(fast_final, strict_final)
            self.assertEqual(fast_untouched_fetches, 1)
            self.assertEqual(strict_untouched_fetches, 2)
            self.assertEqual(fast_edited_fetches, 2)
            self.assertEqual(strict_edited_fetches, 2)

    def test_write_assembly_stream_hash_matches_sha256_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Lengths covering <60, exact 60, >60 non-multiple, crossing small BLOCK.
            catalog = _CountingMemoryCatalog(
                root,
                {
                    ("old", "c1"): "A" * 45,
                    ("old", "c2"): "C" * 120,
                    ("old", "c3"): "G" * 137 + "T" * 19,
                },
            )
            base = _make_baseline(
                catalog,
                [
                    ("chr_short", [_make_segment("s1", _make_source("old", "c1", 1, 45))]),
                    ("chr_exact", [_make_segment("s2", _make_source("old", "c2", 1, 120))]),
                    (
                        "chr_mixed",
                        [
                            _make_segment("s3", _make_source("old", "c3", 1, 137)),
                            _make_segment("g3", length=15),
                            _make_segment("s4", _make_source("old", "c3", 138, 156)),
                        ],
                    ),
                ],
            )
            final = rp.build_final_path(
                base, catalog, [], tool="degap",
                recipe_sha256="a" * 64, baseline_artifact_sha256="b" * 64,
            )
            out = root / "assembly.fa"
            remaining = []
            with mock.patch.object(rp, "BLOCK", 37):
                stream_sha = rp.write_assembly(final, catalog, out, remaining=remaining)
            self.assertEqual(stream_sha, real_digest(out))
            self.assertEqual(len(remaining), 1)
            self.assertEqual((remaining[0]["start"], remaining[0]["end"]), (137, 152))

    def test_prepare_publication_reuses_write_hash_fast_links_canonical_zero_edit_and_respects_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Build a >= 1 MiB 2-chromosome baseline with 1 gap on chr1 and 0 gaps on chr2.
            seq1_l = "ACGT" * 140_000  # 560,000 bp
            seq1_r = "TGCA" * 140_000  # 560,000 bp
            seq2 = "GCTA" * 20_000     # 80,000 bp
            patch_seq = "AACCGGTT"
            catalog = _CountingMemoryCatalog(
                root,
                {
                    ("base", "c1_l"): seq1_l,
                    ("base", "c1_r"): seq1_r,
                    ("base", "c2"): seq2,
                    ("degap", "fill1"): patch_seq,
                },
            )
            base = _make_baseline(
                catalog,
                [
                    (
                        "chr1",
                        [
                            _make_segment("s1", _make_source("base", "c1_l", 1, len(seq1_l))),
                            _make_segment("g1", length=100),
                            _make_segment("s2", _make_source("base", "c1_r", 1, len(seq1_r))),
                        ],
                    ),
                    ("chr2", [_make_segment("s3", _make_source("base", "c2", 1, len(seq2)))]),
                ],
            )
            chr1_full = seq1_l + ("N" * 100) + seq1_r
            canonical_fa = root / "baseline_60.fa"
            _write_wrapped_fasta(canonical_fa, [("chr1", chr1_full), ("chr2", seq2)], width=60)
            self.assertGreaterEqual(canonical_fa.stat().st_size, FAST_STAT_MIN_BYTES)

            wrapped80_fa = root / "baseline_80.fa"
            _write_wrapped_fasta(wrapped80_fa, [("chr1", chr1_full), ("chr2", seq2)], width=80)
            self.assertGreaterEqual(wrapped80_fa.stat().st_size, FAST_STAT_MIN_BYTES)

            native_big = root / "native_big.fa"
            _write_wrapped_fasta(native_big, [("chr1", chr1_full)], width=60)
            native_log = root / "native.log"
            native_log.write_text("ok\n")

            gaps, _ = rp.inspect_baseline(base, catalog)
            edit = Edit(
                edit_id="edit-1",
                tool="degap",
                chromosome="chr1",
                start=gaps[0].start,
                end=gaps[0].end,
                replacement=_make_source("degap", "fill1", 1, len(patch_seq)),
                gap_ids=(gaps[0].gap_id,),
                native_job="native/job-1",
                evidence={"anchor_validation": "unit-test"},
            )

            def make_execution(baseline_path: Path) -> dict:
                return {
                    "status": "success",
                    "tool": "degap",
                    "run_id": "1" * 32,
                    "recipe_sha256": "a" * 64,
                    "baseline_sha256": real_digest(baseline_path),
                    "artifacts": {
                        "native_big.fa": real_digest(native_big),
                        "native.log": real_digest(native_log),
                    },
                }

            # Case 1: With edit -> write_assembly runs, L145 reuses stream hash (0 digest calls on assembly.fa & big inputs).
            digest_calls: list[Path] = []
            with mock.patch.object(pub, "digest", side_effect=lambda p: (digest_calls.append(Path(p).resolve()), real_digest(p))[1]):
                st_edit_fast = root / "staging_edit_fast"
                prov_edit_fast = pub.prepare_publication(
                    st_edit_fast, base, canonical_fa, catalog, [edit], make_execution(canonical_fa), []
                )
            self.assertNotIn((st_edit_fast / "assembly.fa").resolve(), digest_calls)
            self.assertNotIn(canonical_fa.resolve(), digest_calls)
            self.assertNotIn(native_big.resolve(), digest_calls)
            self.assertEqual(prov_edit_fast["artifacts"]["assembly.fa"], real_digest(st_edit_fast / "assembly.fa"))

            # Strict mode with edit -> MUST re-hash assembly.fa and inputs; outputs byte-identical.
            strict_calls: list[Path] = []
            with strict_audit(), mock.patch.object(pub, "digest", side_effect=lambda p: (strict_calls.append(Path(p).resolve()), real_digest(p))[1]):
                st_edit_strict = root / "staging_edit_strict"
                prov_edit_strict = pub.prepare_publication(
                    st_edit_strict, base, canonical_fa, catalog, [edit], make_execution(canonical_fa), []
                )
            self.assertIn((st_edit_strict / "assembly.fa").resolve(), strict_calls)
            self.assertIn(canonical_fa.resolve(), strict_calls)
            self.assertIn(native_big.resolve(), strict_calls)
            self.assertEqual(prov_edit_fast, prov_edit_strict)
            for fname in ("assembly.fa", "final_path.json", "remaining_gaps.tsv", "provenance.json"):
                self.assertEqual((st_edit_fast / fname).read_bytes(), (st_edit_strict / fname).read_bytes())

            # Case 2: 0-edit + canonical 60-bp >=1 MiB baseline -> hardlinks without write_assembly, matches strict byte-for-byte.
            zero_calls: list[Path] = []
            with (
                mock.patch.object(pub, "write_assembly", side_effect=AssertionError("0-edit canonical 60-bp should fast-link")),
                mock.patch.object(pub, "digest", side_effect=lambda p: (zero_calls.append(Path(p).resolve()), real_digest(p))[1]),
            ):
                st_zero_fast = root / "staging_zero_fast"
                prov_zero_fast = pub.prepare_publication(
                    st_zero_fast, base, canonical_fa, catalog, [], make_execution(canonical_fa), []
                )
            self.assertTrue(os.path.samefile(canonical_fa, st_zero_fast / "assembly.fa"))
            self.assertNotIn((st_zero_fast / "assembly.fa").resolve(), zero_calls)
            with strict_audit():
                st_zero_strict = root / "staging_zero_strict"
                prov_zero_strict = pub.prepare_publication(
                    st_zero_strict, base, canonical_fa, catalog, [], make_execution(canonical_fa), []
                )
            self.assertEqual(prov_zero_fast, prov_zero_strict)
            for fname in ("assembly.fa", "final_path.json", "remaining_gaps.tsv", "provenance.json"):
                self.assertEqual((st_zero_fast / fname).read_bytes(), (st_zero_strict / fname).read_bytes())

            # Case 3: 0-edit + 80-bp wrapped baseline -> MUST fall back to write_assembly (canonical 60-bp output) & skip L145 rehash.
            w80_calls: list[Path] = []
            with (
                mock.patch.object(pub, "write_assembly", wraps=rp.write_assembly) as spy_write,
                mock.patch.object(pub, "digest", side_effect=lambda p: (w80_calls.append(Path(p).resolve()), real_digest(p))[1]),
            ):
                st_w80 = root / "staging_w80"
                prov_w80 = pub.prepare_publication(
                    st_w80, base, wrapped80_fa, catalog, [], make_execution(wrapped80_fa), []
                )
            self.assertEqual(spy_write.call_count, 1)
            self.assertNotIn((st_w80 / "assembly.fa").resolve(), w80_calls)
            self.assertEqual((st_w80 / "assembly.fa").read_bytes(), canonical_fa.read_bytes())
            self.assertEqual(prov_w80["artifacts"]["assembly.fa"], real_digest(canonical_fa))

            # Case 4: 0-edit canonical 60-bp with EXDEV on os.link -> streams copy + hash cleanly.
            with mock.patch.object(pub.os, "link", side_effect=OSError("EXDEV")):
                st_exdev = root / "staging_exdev"
                prov_exdev = pub.prepare_publication(
                    st_exdev, base, canonical_fa, catalog, [], make_execution(canonical_fa), []
                )
            self.assertFalse(os.path.samefile(canonical_fa, st_exdev / "assembly.fa"))
            self.assertEqual(prov_exdev, prov_zero_strict)

            # Case 5: Tampered large native artifact header rejected in non-strict mode; body tamper rejected under strict.
            bad_header = root / "bad_header.fa"
            bad_header.write_bytes(b"NOT_A_FASTA_HEADER\n" + (b"A" * FAST_STAT_MIN_BYTES))
            bad_exec = make_execution(canonical_fa)
            bad_exec["artifacts"] = {"bad_header.fa": real_digest(bad_header)}
            with self.assertRaisesRegex(PathError, "native evidence changed"):
                pub.prepare_publication(root / "staging_bad_hdr", base, canonical_fa, catalog, [], bad_exec, [])

            wrong_sha_exec = make_execution(canonical_fa)
            wrong_sha_exec["baseline_sha256"] = "0" * 64
            with strict_audit(), self.assertRaisesRegex(PathError, "baseline-bound"):
                pub.prepare_publication(root / "staging_bad_strict", base, canonical_fa, catalog, [], wrong_sha_exec, [])


class G2LrUnitsDebloatTests(unittest.TestCase):
    def test_best_match_uses_bounded_parallel_sort_512m_and_is_deterministic(self):
        clean_env = {k: v for k, v in os.environ.items() if k not in ("OMP_NUM_THREADS", "GPM_TASK_THREADS")}
        with mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "1"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 1)
        with mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "3"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 3)
        with mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "32"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 4)
        with mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "invalid"}, clear=True):
            val = lr_units._sort_parallelism()
            self.assertGreaterEqual(val, 1)
            self.assertLessEqual(val, 4)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Minimal perl script that outputs received batch lines verbatim so we verify exact sort order.
            script = base / "echo_batch.pl"
            script.write_text("while (<>) { print $_; }\n")
            src = base / "hits.txt"
            rows = [
                "R2:7\tb\t1\n",
                "R1:4\ta\t2\n",
                "R3:9\tb\t3\n",
                "R2:3\ta\t4\n",
                "R1:2\ta\t5\n",
                "R1:8\tb\t6\n",
            ]
            src.write_text("".join(rows))

            seen_cmds: list[list[str]] = []
            seen_envs: list[dict] = []
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "sort":
                    seen_cmds.append(list(cmd))
                    seen_envs.append(dict(kwargs.get("env") or {}))
                return real_run(cmd, *args, **kwargs)

            out_par = base / "out_par.txt"
            out_seq = base / "out_seq.txt"
            with (
                mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "3"}, clear=True),
                mock.patch.object(lr_units, "_execution_memory_limit_bytes", return_value=None),
                mock.patch.object(lr_units.subprocess, "run", side_effect=spy_run),
            ):
                with out_par.open("wb") as stream:
                    lr_units.best_match(script, src, target=1, stdout=stream)
            with (
                mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "1"}, clear=True),
                mock.patch.object(lr_units, "_execution_memory_limit_bytes", return_value=None),
            ):
                with out_seq.open("wb") as stream:
                    lr_units.best_match(script, src, target=1, stdout=stream)

            self.assertEqual(len(seen_cmds), 1)
            cmd = seen_cmds[0]
            self.assertIn("-s", cmd)
            self.assertIn("-t:", cmd)
            self.assertIn("-k1,1", cmd)
            self.assertEqual(cmd[cmd.index("-S") + 1], "512M")
            self.assertEqual(Path(cmd[cmd.index("-T") + 1]).parent, src.parent)
            self.assertIn("--parallel=3", cmd)
            self.assertEqual(seen_envs[0].get("LC_ALL"), "C")
            self.assertEqual(out_par.read_bytes(), out_seq.read_bytes())

    def test_sort_parallelism_precedence_affinity_memory_clamp_and_recipe_env(self):
        clean_env = {k: v for k, v in os.environ.items() if k not in ("OMP_NUM_THREADS", "GPM_TASK_THREADS")}

        # 1. Precedence: smaller positive int when both OMP_NUM_THREADS & GPM_TASK_THREADS are set.
        with mock.patch.dict(os.environ, {**clean_env, "OMP_NUM_THREADS": "1", "GPM_TASK_THREADS": "4"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 1)
        with mock.patch.dict(os.environ, {**clean_env, "OMP_NUM_THREADS": "4", "GPM_TASK_THREADS": "2"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 2)
        with mock.patch.dict(os.environ, {**clean_env, "OMP_NUM_THREADS": "3"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 3)
        with mock.patch.dict(os.environ, {**clean_env, "OMP_NUM_THREADS": "0", "GPM_TASK_THREADS": "2"}, clear=True):
            self.assertEqual(lr_units._sort_parallelism(), 2)

        # 2. Fallback to sched_getaffinity(0) before os.cpu_count(), clamped to 1..4.
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(os, "sched_getaffinity", return_value={0, 1}),
            mock.patch.object(os, "cpu_count", return_value=128),
        ):
            self.assertEqual(lr_units._sort_parallelism(), 2)
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(os, "sched_getaffinity", return_value=set(range(16))),
            mock.patch.object(os, "cpu_count", return_value=128),
        ):
            self.assertEqual(lr_units._sort_parallelism(), 4)
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(os, "sched_getaffinity", side_effect=OSError("unsupported")),
            mock.patch.object(os, "cpu_count", return_value=3),
        ):
            self.assertEqual(lr_units._sort_parallelism(), 3)

        # 3. Finite execution_memory_limit() clamping vs default 512M.
        from lgz_core import q0_regional_execution as qre

        with mock.patch.object(qre, "execution_memory_limit", return_value=512 * 1024 * 1024):
            self.assertEqual(lr_units._sort_buffer_arg(2), "128M")
        with mock.patch.object(qre, "execution_memory_limit", return_value=2 * 1024**3):
            self.assertEqual(lr_units._sort_buffer_arg(2), "256M")
        with mock.patch.object(qre, "execution_memory_limit", return_value=8 * 1024**3):
            self.assertEqual(lr_units._sort_buffer_arg(2), "512M")
        with mock.patch.object(qre, "execution_memory_limit", return_value=None):
            self.assertEqual(lr_units._sort_buffer_arg(2), "512M")

        # best_match forwards clamped -S buffer and preserves -T tmp under source.parent.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = base / "echo_batch.pl"
            script.write_text("while (<>) { print $_; }\n")
            src = base / "hits.txt"
            src.write_text("R2:1\tx\nR1:1\ty\n")
            seen_cmds: list[list[str]] = []
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "sort":
                    seen_cmds.append(list(cmd))
                return real_run(cmd, *args, **kwargs)

            with (
                mock.patch.dict(os.environ, {**clean_env, "OMP_NUM_THREADS": "1", "GPM_TASK_THREADS": "4"}, clear=True),
                mock.patch.object(qre, "execution_memory_limit", return_value=2 * 1024**3),
                mock.patch.object(lr_units.subprocess, "run", side_effect=spy_run),
            ):
                with (base / "out.txt").open("wb") as stream:
                    lr_units.best_match(script, src, target=1, stdout=stream)
            self.assertEqual(len(seen_cmds), 1)
            cmd = seen_cmds[0]
            self.assertEqual(cmd[cmd.index("-S") + 1], "256M")
            self.assertIn("--parallel=1", cmd)
            self.assertEqual(Path(cmd[cmd.index("-T") + 1]).parent, src.parent)

        # 4. refinement_recipes.make_invocation sets GPM_TASK_THREADS alongside OMP_NUM_THREADS.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "prefix"
            (prefix / "bin").mkdir(parents=True)
            for tool_bin in ("LR_Gapcloser.sh", "bash", "python"):
                p = prefix / "bin" / tool_bin
                p.write_text("#!/bin/sh\nexit 0\n")
                p.chmod(0o755)
            baseline = base / "baseline.fa"
            baseline.write_text(">chr1\nAAAA\n")
            reads = base / "reads.fa"
            reads.write_text(">r1\nAAAA\n")
            native_dir = base / "native"
            native_dir.mkdir()
            with mock.patch.dict(os.environ, {**clean_env, "GPM_TASK_THREADS": "8"}, clear=True):
                inv = refinement_recipes.make_invocation(
                    "lrgapcloser",
                    baseline,
                    {"hifi": [str(reads)], "ont": []},
                    native_dir,
                    threads=2,
                    prefix=prefix,
                )
            self.assertEqual(inv.environment["OMP_NUM_THREADS"], "2")
            self.assertEqual(inv.environment["GPM_TASK_THREADS"], "2")

    def _setup_lr_store(self, root: Path, run_id: str, *, large_fasta: bool = False):
        base = root / "04_refinement/04_lrgapcloser"
        paths = {k: base / k / run_id for k in ("01_inputs", "02_jobs", "03_native")}
        for k in ("01_inputs", "02_jobs"):
            paths[k].mkdir(parents=True, exist_ok=True)
        inp = paths["01_inputs"] / "baseline.fa"
        if large_fasta:
            seq = ("ACGT" * 270_000) + ("N" * 100) + "CCCC"
        else:
            seq = "AAAA" + ("N" * 100) + "CCCC"
        _write_wrapped_fasta(inp, [("chr1", seq)], width=60)
        reads = root / "reads.fa"
        if not reads.exists():
            reads.write_text(">r1\nAAAAGTCCCC\n")
        driver = paths["02_jobs"] / "native_driver.sh"
        driver.write_text("#!/bin/bash\n# pinned\n")
        out_dir = paths["03_native"] / "output"
        cmd = (
            "/bin/bash", "-e", "-o", "pipefail", str(driver),
            "-i", str(inp), "-l", str(reads), "-s", "p", "-t", "2", "-n", "1", "-r", "3",
            "-o", str(out_dir),
        )
        inv = Invocation(
            "lrgapcloser", cmd, paths["03_native"],
            {"LC_ALL": "C", "LANG": "C", "CGAT_LR_PROGRAM_DIR": str(Path(sys.executable).parent)},
            ("iteration-1/gapclosed.fasta",),
            {"name": "lr", "threads": 2, "driver_patch": {"after_sha256": real_digest(driver)}},
        )
        recipe = {
            "threads": 2, "runtime_sha256": "r" * 64,
            "reads": [{"path": str(reads), "sha256": real_digest(reads)}],
            "baseline_sha256": "b" * 64, "baseline_final_path_sha256": "f" * 64,
            "baseline_source_files": {"orig": "ok"},
            "chromosome_names": {"chr1": "chr1"},
        }
        ih = {str(inp): real_digest(inp), str(reads): real_digest(reads)}
        nb = native_checkpoint.binding(inv, recipe, paths, ih)
        with mock.patch.object(lr_units, "generated_driver", return_value=b"#!/bin/bash\n# recovery\n"):
            _, req_path = lr_units.launch(root, inv, paths, {"run_id": run_id, "threads": 2}, nb)
        req = native_units.checked_json(root, req_path)
        store = lr_units.LrUnits(req, create=True)
        (out_dir / "tmp").mkdir(parents=True)
        (out_dir / "iteration-1/db").mkdir(parents=True)
        (out_dir / "iteration-1/tmp").mkdir(parents=True)
        shutil.copyfile(inp, out_dir / "genome_uc.fasta")
        (out_dir / "LR.fasta").write_text(">LR1\nAAAAGTCCCC\n")
        (out_dir / "LR_length").write_text("LR1\t10\n")
        (out_dir / "tmp/x00").write_text(">tag\nACGT\n")
        for suf in ("amb", "ann", "bwt", "pac", "sa"):
            (out_dir / f"iteration-1/db/genome.{suf}").write_bytes(b"idx")
        owner = {
            "schema": "cgat.native-iteration-owner", "run_id": run_id,
            "pid": os.getpid(), "start": lr_units.process_identity(os.getpid()),
            "request_sha256": real_digest(req_path), "status": "running",
        }
        native_units.seal(store.jobs / lr_units.OWNER, owner)
        return store, owner, out_dir, seq

    def test_lr_publish_hashes_once_on_hardlink_and_catches_exdev_and_strict_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            initialize_workspace(root)

            # 1. Default mode with >=1 MiB gapclosed.fasta: single pass on commit, hardlink + 0 re-hash on restore & capture.
            s1, owner1, out1, seq = self._setup_lr_store(root, "1" * 32, large_fasta=True)
            self.assertEqual(s1.restore(1), 1)
            gapclosed1 = out1 / "iteration-1/gapclosed.fasta"
            info1 = out1 / "iteration-1/tmp/info_filter2"
            _write_wrapped_fasta(gapclosed1, [("chr1", seq.replace("N" * 100, "G" * 10))], width=60)
            info1.write_text("chr1(:1-100\tLR1(:1-10(:+\tchr1(:1-100\n")
            self.assertGreaterEqual(gapclosed1.stat().st_size, FAST_STAT_MIN_BYTES)

            digest_calls: list[Path] = []
            fact_calls: list[Path] = []
            fasta_calls: list[Path] = []
            real_fasta_facts = native_checkpoint.fasta_facts
            with (
                mock.patch.object(lr_units, "digest", side_effect=lambda p: (digest_calls.append(Path(p).resolve()), real_digest(p))[1]),
                mock.patch.object(lr_units, "file_fact", side_effect=lambda p, **kw: (fact_calls.append(Path(p).resolve()), native_units.file_fact(p, **kw))[1]),
                mock.patch.object(native_checkpoint, "fasta_facts", side_effect=lambda p, n: (fasta_calls.append(Path(p).resolve()), real_fasta_facts(p, n))[1]),
            ):
                self.assertEqual(s1.commit(1), 0)

            self.assertEqual(fasta_calls.count(gapclosed1.resolve()), 1, "gapclosed.fasta read once via fasta_facts")
            self.assertEqual(len(fasta_calls), 1, "validate_bundle must not re-read temporary/gapclosed.fasta")
            self.assertNotIn(gapclosed1.resolve(), fact_calls, "gapclosed.fasta must not be re-hashed by file_fact")
            self.assertFalse(
                any(p.name == "gapclosed.fasta" for p in digest_calls),
                f"hardlinked gapclosed.fasta must not be re-hashed by digest(): {digest_calls}",
            )
            self.assertFalse(
                any(p.name == "info_filter2" for p in digest_calls),
                f"hardlinked info_filter2 must not be re-hashed by digest(): {digest_calls}",
            )

            native_units.seal(s1.jobs / lr_units.OWNER, {**owner1, "status": "finished", "returncode": 0})
            s1.write_summary(0)

            # capture_units validates sealed copy once and skips same-inode re-hash of consumed output.
            cap_calls: list[Path] = []
            with mock.patch.object(lr_units, "digest", side_effect=lambda p: (cap_calls.append(Path(p).resolve()), real_digest(p))[1]):
                lr_units.capture_units(root, "1" * 32, 0, required=True)
            self.assertNotIn(gapclosed1.resolve(), cap_calls)

            # 2. Restore on >=1 MiB output hardlinks and skips redundant copy + digest in non-strict mode.
            s2, owner2, out2, _ = self._setup_lr_store(root, "2" * 32, large_fasta=True)
            restore_digest_calls: list[Path] = []
            with mock.patch.object(lr_units, "digest", side_effect=lambda p: (restore_digest_calls.append(Path(p).resolve()), real_digest(p))[1]):
                self.assertEqual(s2.restore(1), 0)
            gapclosed2 = out2 / "iteration-1/gapclosed.fasta"
            self.assertTrue(os.path.samefile(gapclosed1, gapclosed2))
            self.assertNotIn(gapclosed2.resolve(), restore_digest_calls)

            # 3. EXDEV fallback on os.link still runs digest(target) and catches a corrupted copy.
            s3, _, out3, _ = self._setup_lr_store(root, "3" * 32, large_fasta=False)
            self.assertEqual(s3.restore(1), 1)
            gapclosed3 = out3 / "iteration-1/gapclosed.fasta"
            info3 = out3 / "iteration-1/tmp/info_filter2"
            _write_wrapped_fasta(gapclosed3, [("chr1", "AAAAGTCCCC")], width=60)
            info3.write_text("row1\n")

            def corrupt_copy(src, dst):
                Path(dst).write_bytes(b">chr1\nTTTTTTTTTT\n")

            with (
                mock.patch.object(lr_units.os, "link", side_effect=OSError("EXDEV")),
                mock.patch.object(lr_units.shutil, "copyfile", side_effect=corrupt_copy),
            ):
                with self.assertRaisesRegex(PathError, "changed while sealing"):
                    s3.commit(1)

            # 4. Strict mode (CGAT_STRICT_VERIFY=1) runs full independent hashing on commit.
            s4, _, out4, _ = self._setup_lr_store(root, "4" * 32, large_fasta=False)
            self.assertEqual(s4.restore(1), 1)
            _write_wrapped_fasta(out4 / "iteration-1/gapclosed.fasta", [("chr1", "AAAAGTCCCC")], width=60)
            (out4 / "iteration-1/tmp/info_filter2").write_text("row1\n")
            strict_digest_calls: list[Path] = []
            with strict_audit(), mock.patch.object(lr_units, "digest", side_effect=lambda p: (strict_digest_calls.append(Path(p).resolve()), real_digest(p))[1]):
                self.assertEqual(s4.commit(1), 0)
            self.assertGreaterEqual(
                sum(1 for p in strict_digest_calls if p.name == "gapclosed.fasta"),
                2,
                "strict mode must run post-link digest and validate_bundle digest",
            )


class G3DegapUnitsDebloatTests(unittest.TestCase):
    def _setup_degap_attempt(self, root: Path, run_id: str):
        base = root / "04_refinement/01_degap"
        jobs_dir = base / "02_jobs" / run_id
        native_dir = base / "03_native" / run_id
        prep = native_dir / "01.reads_preprocessor"
        job_name = "chr1.1.bidirectional"
        job_dir = native_dir / "03.gap_filling" / job_name
        jobs_dir.mkdir(parents=True, exist_ok=True)
        prep.mkdir(parents=True, exist_ok=True)
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "seqleft.fasta").write_text(">l\nAAAA\n")
        (job_dir / "seqright.fasta").write_text(">r\nCCCC\n")
        (job_dir / "run.sh").write_text(
            f"python DEGAP.py --mode gapfiller --out {job_dir} "
            f"--seqleft {job_dir}/seqleft.fasta --seqright {job_dir}/seqright.fasta\n"
        )
        request = {
            "schema": "cgat.native-refinement-launch",
            "schema_version": 1,
            "root": str(root),
            "tool": "degap",
            "run_id": run_id,
            "command": ["python", "AutoGapfiller.py"],
            "cwd": str(native_dir.parent),
            "helpers": {},
            "session": {"native_binding": {"run": "test"}, "threads": 1, "helpers": {}},
        }
        native_units.seal(jobs_dir / native_units.REQUEST, request)
        store = degap_units.DegapUnits(request, create=True)
        job = {"job_name": job_name, "job_dir": str(job_dir), "direction": "bidirectional"}
        return store, job_dir, job

    def _populate_family_outputs(self, job_dir: Path, *, large_final: bool = True):
        final_name = job_dir.name + ".final.fa"
        seq = ("ACGT" * 280_000) if large_final else "AAAAGTCCCC"
        _write_wrapped_fasta(job_dir / final_name, [("candidate", seq)], width=60)
        other_files = {
            "family-components.fa": ">flank\nAAAA\n",
            "process.agp": "# agp\n",
            "process.log": "controlled family search\n",
            "process.summary": "summary\n",
            "family-report.html": "<html>ok</html>",
            "connection-diagnostics.json": "[]\n",
            "run.stdout.log": "stdout\n",
            "run.stderr.log": "stderr\n",
        }
        for name, text in other_files.items():
            (job_dir / name).write_text(text)
        fam_artifacts = {
            name: real_digest(job_dir / name)
            for name in (
                final_name,
                "family-components.fa",
                "process.agp",
                "process.log",
                "process.summary",
                "family-report.html",
                "connection-diagnostics.json",
            )
        }
        payload = {
            "schema": "degap-family-result-v1",
            "status": "closed",
            "winner": {},
            "final_sequence": final_name,
            "total_rounds": 1,
            "gap_length": 2,
            "families": [{"key": "L", "stop_reason": None}, {"key": "R", "stop_reason": None}],
            "artifacts": fam_artifacts,
        }
        payload["payload_sha256"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        (job_dir / degap_units.FAMILY).write_text(json.dumps(payload))
        return final_name

    def test_degap_units_skips_same_inode_rehash_on_hardlink_and_preserves_exdev_and_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            initialize_workspace(root)

            # 1. Fresh run with >=1 MiB final.fa: hardlinks and skips post-link & validate_bundle digest.
            s1, job_dir1, job1 = self._setup_degap_attempt(root, "1" * 32)
            final_name = job1["job_name"] + ".final.fa"

            def fake_original(_executor, _job_info):
                self._populate_family_outputs(job_dir1, large_final=True)
                return {
                    "status": "success",
                    "exit_code": 0,
                    "job_name": job1["job_name"],
                    "job_dir": str(job_dir1),
                    "elapsed_time": 0.5,
                }

            run_digest_calls: list[Path] = []
            with (
                mock.patch.object(degap_units, "_ORIGINAL", side_effect=fake_original),
                mock.patch.object(degap_units, "digest", side_effect=lambda p: (run_digest_calls.append(Path(p).resolve()), real_digest(p))[1]),
            ):
                res1 = s1.run(None, {"job": job1})
            self.assertFalse(res1["cgat_native_unit"]["reused"])
            sealed1 = (root / res1["cgat_native_unit"]["receipt"]).parent / "outputs" / final_name
            self.assertGreaterEqual((job_dir1 / final_name).stat().st_size, FAST_STAT_MIN_BYTES)
            self.assertTrue(os.path.samefile(job_dir1 / final_name, sealed1))
            self.assertFalse(
                any(p.name == final_name and "native_units" in str(p) for p in run_digest_calls),
                f"hardlinked sealed {final_name} must not be re-hashed in run()/validate_bundle(): {run_digest_calls}",
            )
            s1.write_summary(0)

            # capture_units skips same-inode re-hash of consumed job_dir1/final_name.
            cap_calls: list[Path] = []
            with mock.patch.object(degap_units, "digest", side_effect=lambda p: (cap_calls.append(Path(p).resolve()), real_digest(p))[1]):
                degap_units.capture_units(root, "1" * 32, 0, required=True)
            self.assertNotIn((job_dir1 / final_name).resolve(), cap_calls)

            # 2. Replay run (cache hit) hardlinks large output and skips redundant digest on restored & sealed target.
            s2, job_dir2, job2 = self._setup_degap_attempt(root, "2" * 32)
            replay_calls: list[Path] = []
            with (
                mock.patch.object(degap_units, "_ORIGINAL", side_effect=AssertionError("should reuse cached unit")),
                mock.patch.object(degap_units, "digest", side_effect=lambda p: (replay_calls.append(Path(p).resolve()), real_digest(p))[1]),
            ):
                res2 = s2.run(None, {"job": job2})
            self.assertTrue(res2["cgat_native_unit"]["reused"])
            self.assertTrue(os.path.samefile(sealed1, job_dir2 / final_name))
            self.assertNotIn((job_dir2 / final_name).resolve(), replay_calls)

            # 3. EXDEV fallback on os.link still runs digest(target) and catches a corrupted copy.
            s3, job_dir3, job3 = self._setup_degap_attempt(root, "3" * 32)

            def fake_original3(_executor, _job_info):
                self._populate_family_outputs(job_dir3, large_final=True)
                return {
                    "status": "success",
                    "exit_code": 0,
                    "job_name": job3["job_name"],
                    "job_dir": str(job_dir3),
                    "elapsed_time": 0.5,
                }

            real_copyfile = shutil.copyfile

            def corrupt_final_copy(src, dst):
                if Path(src).name == final_name:
                    Path(dst).write_bytes(b">candidate\nTTTT\n")
                else:
                    real_copyfile(src, dst)

            with (
                mock.patch.object(degap_units, "_ORIGINAL", side_effect=fake_original3),
                mock.patch.object(s3, "find", return_value=None),
                mock.patch.object(degap_units.os, "link", side_effect=OSError("EXDEV")),
                mock.patch.object(degap_units.shutil, "copyfile", side_effect=corrupt_final_copy),
            ):
                with self.assertRaisesRegex(PathError, "changed while sealing"):
                    s3.run(None, {"job": job3})

            # 4. Strict mode (CGAT_STRICT_VERIFY=1) copies instead of hardlinking and runs full digest checks.
            s4, job_dir4, job4 = self._setup_degap_attempt(root, "4" * 32)
            strict_calls: list[Path] = []
            with (
                strict_audit(),
                mock.patch.object(degap_units, "_ORIGINAL", side_effect=AssertionError("should reuse cached unit")),
                mock.patch.object(degap_units, "digest", side_effect=lambda p: (strict_calls.append(Path(p).resolve()), real_digest(p))[1]),
            ):
                res4 = s4.run(None, {"job": job4})
            self.assertTrue(res4["cgat_native_unit"]["reused"])
            sealed4 = (root / res4["cgat_native_unit"]["receipt"]).parent / "outputs" / final_name
            self.assertFalse(os.path.samefile(sealed1, job_dir4 / final_name))
            self.assertFalse(os.path.samefile(job_dir4 / final_name, sealed4))
            self.assertIn((job_dir4 / final_name).resolve(), strict_calls)
            self.assertTrue(
                any(p.name == final_name and ("4" * 32) in str(p) and "native_units" in str(p) for p in strict_calls),
                f"strict mode must hash sealed copy in native_units: {strict_calls}",
            )


if __name__ == "__main__":
    unittest.main()
