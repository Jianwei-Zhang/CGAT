from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server.tests.test_q0_admission import EvidenceFixture, bridge_fixture, dna
from server.tests.test_q0_publication import complete_workspace
from server.tools import lgz_prepare_inputs as producer
from server.tools.lgz_core import q0_chimera_assay as assay_mod
from server.tools.lgz_core import q0_publication as pub_mod
from server.tools.lgz_core.common import (
    read_fasta,
    sha256_file as common_sha256_file,
    write_fasta,
    write_fasta_and_sha256,
)
from server.tools.lgz_core.q0_sources import Q0EvidenceError
from server.tools.runtime_verification import FAST_STAT_MIN_BYTES


def _prepare_args(server_dir: Path, *, threads: int = 1) -> argparse.Namespace:
    return argparse.Namespace(
        server_dir=server_dir,
        reads=[],
        reads_qc="standard",
        meryl="meryl",
        merqury="merqury.sh",
        craq="craq",
        threads=threads,
        memory_gb=80,
        kmer_size=21,
        no_auto_q0_breakpoints=True,
    )


def _rewrite_partition_locators(root: Path) -> list[Path]:
    """Copy each dataset FASTA into data/partitions/chr/chr1/<ds>.fa and point source_seq_locator.tsv there."""
    part_dir = root / "data/partitions/chr/chr1"
    part_dir.mkdir(parents=True, exist_ok=True)
    locator_path = root / "metadata/source_seq_locator.tsv"
    lines = locator_path.read_text(encoding="utf-8").splitlines()
    header = lines[0]
    new_lines = [header]
    part_files: dict[str, Path] = {}
    for line in lines[1:]:
        ds, seq_name, src_rel = line.split("\t")
        if ds not in part_files:
            dst = part_dir / f"{ds}.fa"
            dst.write_bytes((root / src_rel).read_bytes())
            part_files[ds] = dst
        new_lines.append(f"{ds}\t{seq_name}\tdata/partitions/chr/chr1/{ds}.fa")
    locator_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return list(part_files.values())


class TestQ0PrepareDebloat(unittest.TestCase):
    # ------------------------------------------------------------------
    # B2-1: locator_fasta_cache & O(1) .fai reference lengths
    # ------------------------------------------------------------------
    def test_b2_1_locator_skips_partition_fasta_reads_in_nonstrict_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture, _ = bridge_fixture()
            root = complete_workspace(fixture, Path(tmp))
            part_files = {p.resolve() for p in _rewrite_partition_locators(root)}
            read_paths: list[Path] = []
            real_read_fasta = producer.read_fasta

            def tracked_read_fasta(path: Path):
                read_paths.append(Path(path).resolve())
                return real_read_fasta(path)

            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                mock.patch.object(producer, "read_fasta", side_effect=tracked_read_fasta),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                producer.prepare(_prepare_args(root, threads=2))

            self.assertFalse(part_files & set(read_paths), f"partition FASTAs were read: {part_files & set(read_paths)}")
            ref_resolved = (root / "data/reference/ref.fa").resolve()
            self.assertNotIn(ref_resolved, read_paths, "reference FASTA should be loaded via fresh .fai")
            # Partition files still remain bound in input_identity for checkpoint compatibility.
            cp = json.loads((root / "grt/checkpoints/donor_freeze.json").read_text(encoding="utf-8"))
            input_paths = {item["path"] for item in cp["fingerprint_payload"]["inputs"]}
            for part in part_files:
                self.assertIn(part.relative_to(root.resolve()).as_posix(), input_paths)

    def test_b2_1_locator_rejects_empty_partition_in_nonstrict_and_mismatch_in_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture, _ = bridge_fixture()
            root = complete_workspace(fixture, Path(tmp) / "ws_empty")
            part_files = _rewrite_partition_locators(root)
            part_files[0].write_bytes(b"")
            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(SystemExit, "missing or empty"):
                    producer.prepare(_prepare_args(root))

            root_strict = complete_workspace(fixture, Path(tmp) / "ws_strict")
            part_files_strict = _rewrite_partition_locators(root_strict)
            # Mutate one base inside partition FASTA -> strict mode MUST detect mismatch.
            raw = part_files_strict[0].read_text(encoding="utf-8")
            header, seq_line = raw.splitlines()[0], raw.splitlines()[1]
            flipped = ("C" if seq_line[0] != "C" else "G") + seq_line[1:]
            part_files_strict[0].write_text(f"{header}\n{flipped}\n", encoding="utf-8")
            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(SystemExit, "source locator sequence differs"):
                    producer.prepare(_prepare_args(root_strict))

    def test_b2_1_reference_lengths_from_fresh_fai_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_fa = root / "data/reference/ref.fa"
            write_fasta(ref_fa, [("chr1", "ACGT" * 25), ("chr2", "TGCA" * 40)])
            fai = ref_fa.with_name(ref_fa.name + ".fai")
            # Build exact fresh .fai (mtime >= fasta mtime)
            fai.write_text("chr1\t100\t6\t80\t81\nchr2\t160\t114\t80\t81\n", encoding="utf-8")
            ref_row = {"fasta_relpath": "data/reference/ref.fa", "fai_relpath": "data/reference/ref.fa.fai"}

            with mock.patch.object(producer, "_scan_fasta_lengths", side_effect=AssertionError("should use fresh .fai")):
                order, lengths = producer.read_reference_lengths(root, ref_row, ref_fa)
            self.assertEqual(order, ["chr1", "chr2"])
            self.assertEqual(lengths, {"chr1": 100, "chr2": 160})

            # Stale .fai (older mtime than FASTA) -> must fall back to streaming FASTA scan
            ref_mtime = ref_fa.stat().st_mtime_ns
            os.utime(fai, ns=(ref_mtime - 10_000_000_000, ref_mtime - 10_000_000_000))
            fai.write_text("chr1\t999999\t6\t80\t81\n", encoding="utf-8")
            os.utime(fai, ns=(ref_mtime - 10_000_000_000, ref_mtime - 10_000_000_000))
            order_stale, lengths_stale = producer.read_reference_lengths(root, ref_row, ref_fa)
            self.assertEqual(order_stale, ["chr1", "chr2"])
            self.assertEqual(lengths_stale, {"chr1": 100, "chr2": 160})

            # Malformed .fai (fresh mtime, corrupt integer) -> must fall back cleanly
            fai.write_text("chr1\tnot_an_int\t6\t80\t81\n", encoding="utf-8")
            order_bad, lengths_bad = producer.read_reference_lengths(root, ref_row, ref_fa)
            self.assertEqual(order_bad, ["chr1", "chr2"])
            self.assertEqual(lengths_bad, {"chr1": 100, "chr2": 160})

            # Missing .fai -> must fall back cleanly
            fai.unlink()
            order_miss, lengths_miss = producer.read_reference_lengths(root, ref_row, ref_fa)
            self.assertEqual(order_miss, ["chr1", "chr2"])
            self.assertEqual(lengths_miss, {"chr1": 100, "chr2": 160})

    # ------------------------------------------------------------------
    # B2-2: single-pass dataset hashing, write_fasta_and_sha256, path_hashes
    # ------------------------------------------------------------------
    def test_b2_2_write_fasta_and_sha256_byte_exact_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records = [
                ("short", "ACGTN"),
                ("exact80", "A" * 80),
                ("multiline", ("ACGT" * 25_000) + "GCTA"),
            ]
            p_plain = root / "plain.fa"
            p_stream = root / "stream.fa"
            write_fasta(p_plain, records)
            stream_digest = write_fasta_and_sha256(p_stream, records)
            self.assertEqual(p_plain.read_bytes(), p_stream.read_bytes())
            self.assertEqual(stream_digest, hashlib.sha256(p_plain.read_bytes()).hexdigest())
            self.assertEqual(stream_digest, common_sha256_file(p_stream))

            # Empty record list parity
            p_empty_plain = root / "empty_plain.fa"
            p_empty_stream = root / "empty_stream.fa"
            write_fasta(p_empty_plain, [])
            empty_digest = write_fasta_and_sha256(p_empty_stream, [])
            self.assertEqual(p_empty_plain.read_bytes(), p_empty_stream.read_bytes())
            self.assertEqual(empty_digest, hashlib.sha256(b"").hexdigest())

    def test_b2_2_dataset_hashed_once_and_outputs_reused_without_rehash(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture, _ = bridge_fixture()
            root = complete_workspace(fixture, Path(tmp))
            prod_calls: list[Path] = []
            real_prod_sha = producer.sha256_file

            def count_prod_sha(path: Path) -> str:
                prod_calls.append(Path(path).resolve())
                return real_prod_sha(path)

            with (
                mock.patch.object(producer, "sha256_file", side_effect=count_prod_sha),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                producer.prepare(_prepare_args(root, threads=4))

            counts = Counter(prod_calls)
            for ds in ("a", "b", "c"):
                ds_fa = (root / f"data/datasets/{ds}.fa").resolve()
                self.assertEqual(counts[ds_fa], 1, f"dataset {ds} hashed {counts[ds_fa]} times")
            # Staged q0.fa and donor FASTAs must NEVER be hashed via producer.sha256_file
            for called in prod_calls:
                self.assertNotEqual(called.name, "q0.fa", "q0.fa should be stream-hashed during write")
                self.assertFalse(
                    called.parent.name == "donors" and called.suffix == ".fa",
                    f"donor FASTA {called.name} should be stream-hashed during write",
                )

    def test_b2_2_path_hashes_reuses_precomputed_and_parallelizes_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f1 = root / "grt/q/q0.fa"
            f2 = root / "grt/donors/d0-test.fa"
            f3 = root / "metadata/a.tsv"
            f4 = root / "metadata/b.tsv"
            h1 = write_fasta_and_sha256(f1, [("chr1", "ACGT" * 50)])
            h2 = write_fasta_and_sha256(f2, [("m1", "TGCA" * 50)])
            f3.parent.mkdir(parents=True, exist_ok=True)
            f3.write_text("col\n1\n", encoding="utf-8")
            f4.write_text("col\n2\n", encoding="utf-8")

            hashed: list[Path] = []
            real_sha = producer.sha256_file

            def spy_sha(path: Path) -> str:
                hashed.append(Path(path).resolve())
                return real_sha(path)

            with mock.patch.object(producer, "sha256_file", side_effect=spy_sha):
                out = producer.path_hashes(
                    [f4, f2, f3, f1],
                    root,
                    precomputed_hashes={f1: h1, f2: h2},
                    max_workers=4,
                )

            self.assertEqual(list(out.keys()), sorted(out.keys()))
            self.assertEqual(out["grt/q/q0.fa"], h1)
            self.assertEqual(out["grt/donors/d0-test.fa"], h2)
            self.assertEqual(out["metadata/a.tsv"], real_sha(f3))
            self.assertEqual(out["metadata/b.tsv"], real_sha(f4))
            self.assertEqual(set(hashed), {f3.resolve(), f4.resolve()})

    # ------------------------------------------------------------------
    # B2-3: fast_file_identity for >= 1 MiB HiFi read libraries
    # ------------------------------------------------------------------
    def test_b2_3_fast_file_identity_avoids_full_sha256_on_large_libs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            small_lib = root / "small.fq.gz"
            small_lib.write_bytes(b"@r1\nACGT\n+\nIIII\n" * 64)
            large_lib = root / "large.fq.gz"
            payload = (b"A" * 65536) + (b"C" * FAST_STAT_MIN_BYTES) + (b"G" * 65536)
            large_lib.write_bytes(payload)
            exact_small = hashlib.sha256(small_lib.read_bytes()).hexdigest()
            exact_large = hashlib.sha256(payload).hexdigest()

            # Non-strict mode: <1 MiB uses exact sha256_file; >=1 MiB skips sha256_file
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
                self.assertEqual(assay_mod.fast_file_identity(small_lib), exact_small)
                with mock.patch.object(assay_mod, "sha256_file", side_effect=AssertionError("must not full-hash >=1MiB")):
                    fast_id = assay_mod.fast_file_identity(large_lib)
                self.assertRegex(fast_id, r"^[0-9a-f]{64}$")
                self.assertEqual(fast_id, assay_mod.fast_file_identity(large_lib))

                # Boundary edit changes fast_file_identity
                mutated = bytearray(payload)
                mutated[-1] = ord("T")
                large_lib.write_bytes(bytes(mutated))
                self.assertNotEqual(assay_mod.fast_file_identity(large_lib), fast_id)

            # Strict mode: >=1 MiB MUST fall back to exact sha256_file
            large_lib.write_bytes(payload)
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                self.assertEqual(assay_mod.fast_file_identity(large_lib), exact_large)

    def test_b2_3_run_local_read_assay_skips_full_hash_when_all_prebroken(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            large_lib = root / "hifi_big.fastq.gz"
            large_lib.write_bytes(b"N" * (FAST_STAT_MIN_BYTES + 131072))

            dummy_spec = assay_mod.TargetSpec(
                candidate_index=0,
                junc_id="j0",
                junc_len=4000,
                local_a=1900,
                local_b=2100,
                alt_left_id=None,
                alt_left_len=0,
                local_alt_left=0,
                alt_left_source=None,
                alt_right_id=None,
                alt_right_len=0,
                local_alt_right=0,
                alt_right_source=None,
                pre_breaker_reason="low_complexity_repeat_flank",
            )
            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                mock.patch.object(assay_mod, "build_local_assay_targets", return_value=[dummy_spec]),
                mock.patch.object(assay_mod, "sha256_file", side_effect=AssertionError("must not full-hash >=1MiB")),
            ):
                results = assay_mod.run_local_read_assay(
                    assessments=[object()],  # type: ignore[list-item]
                    read_libraries=[large_lib],
                    fasta_paths={},
                    work_dir=root / "work",
                )
            self.assertEqual(len(results), 1)
            self.assertEqual(len(results[0].libraries), 1)
            self.assertRegex(results[0].libraries[0], r"^[0-9a-f]{64}$")
            self.assertRegex(results[0].evidence_sha256, r"^[0-9a-f]{64}$")

            # Explicit library_hashes entry is preserved directly
            explicit_hex = "b" * 64
            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                mock.patch.object(assay_mod, "build_local_assay_targets", return_value=[dummy_spec]),
                mock.patch.object(assay_mod, "sha256_file", side_effect=AssertionError("must use explicit library_hashes")),
            ):
                res_explicit = assay_mod.run_local_read_assay(
                    assessments=[object()],  # type: ignore[list-item]
                    read_libraries=[large_lib],
                    fasta_paths={},
                    library_hashes={large_lib.resolve(): explicit_hex},
                    work_dir=root / "work_explicit",
                )
            self.assertEqual(res_explicit[0].libraries, (explicit_hex,))

    # ------------------------------------------------------------------
    # B2-4: validate_prepared_q0 avoids open_sources in fast_staged mode
    # ------------------------------------------------------------------
    def test_b2_4_validate_prepared_q0_skips_open_sources_in_fast_staged(self):
        with tempfile.TemporaryDirectory() as tmp:
            chr_len = FAST_STAT_MIN_BYTES + 10_000
            fixture = EvidenceFixture({"chr1": chr_len})
            seq = dna(chr_len, 19)
            src = fixture.source("ctg1", seq, "a")
            fixture.ref(src, (0, chr_len), (0, chr_len), chromosome="chr1")
            root = complete_workspace(fixture, Path(tmp))

            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                mock.patch.object(pub_mod, "open_sources", side_effect=AssertionError("fast_staged must not call open_sources")),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                producer.prepare(_prepare_args(root, threads=2))

            # Direct call with expected + source_lengths also skips open_sources
            sel = json.loads((root / pub_mod.SELECTION).read_text(encoding="utf-8"))
            expected_backbone = pub_mod.Backbone({}, sel["construction"])
            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                mock.patch.object(pub_mod, "open_sources", side_effect=AssertionError("must not call open_sources")),
            ):
                frozen = pub_mod.validate_prepared_q0(
                    root,
                    source_root=root,
                    expected=expected_backbone,
                    source_lengths={("a", "ctg1"): chr_len},
                )
            self.assertEqual(frozen["schema"], pub_mod.FREEZE_SCHEMA)

            # Wrong source_lengths must still fail cleanly
            with (
                mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}),
                mock.patch.object(pub_mod, "open_sources", side_effect=AssertionError("must not call open_sources")),
            ):
                with self.assertRaisesRegex(Q0EvidenceError, "frozen source changed"):
                    pub_mod.validate_prepared_q0(
                        root,
                        source_root=root,
                        expected=expected_backbone,
                        source_lengths={("a", "ctg1"): chr_len - 1},
                    )

            # Strict mode MUST still invoke open_sources for full byte-by-byte verification
            with mock.patch.object(pub_mod, "open_sources", wraps=pub_mod.open_sources) as spy_open:
                pub_mod.validate_prepared_q0(
                    root,
                    source_root=root,
                    expected=expected_backbone,
                    verify_mode="strict",
                    source_lengths={("a", "ctg1"): chr_len},
                )
            self.assertGreaterEqual(spy_open.call_count, 1)

    # ------------------------------------------------------------------
    # B2-5: parallel vs serial donor set build byte-identical outputs
    # ------------------------------------------------------------------
    def test_b2_5_parallel_donor_sets_byte_identical_to_serial(self):
        with tempfile.TemporaryDirectory() as tmp:
            def make_tel_workspace(base: Path) -> Path:
                fixture = EvidenceFixture({"chr1": 6000})
                tel_repeat = "TTTAGGG" * 100  # 700 bp >= MIN_TELOMERE_BP (500)
                s_a = fixture.source("a_ctg", tel_repeat + dna(2500, 11), "a")
                s_b = fixture.source("b_ctg", dna(3500, 23) + ("CCCTAAA" * 90), "b")
                fixture.ref(s_a, (0, len(fixture.sources[s_a])), (0, len(fixture.sources[s_a])), chromosome="chr1")
                fixture.ref(s_b, (0, len(fixture.sources[s_b])), (1500, 1500 + len(fixture.sources[s_b])), chromosome="chr1")
                return complete_workspace(fixture, base)

            root_serial = make_tel_workspace(Path(tmp) / "serial")
            root_parallel = make_tel_workspace(Path(tmp) / "parallel")

            with contextlib.redirect_stdout(io.StringIO()):
                producer.prepare(_prepare_args(root_serial, threads=1))
                producer.prepare(_prepare_args(root_parallel, threads=4))

            rel_targets = [
                "grt/q/q0.fa",
                "metadata/grt_recipe.tsv",
                "metadata/grt_donor_sets.tsv",
                "metadata/grt_donor_members.tsv",
                "metadata/grt_donor_fragments.tsv",
                "metadata/grt_q0_freeze.json",
            ]
            for rel in rel_targets:
                self.assertEqual(
                    (root_serial / rel).read_bytes(),
                    (root_parallel / rel).read_bytes(),
                    f"serial vs parallel diverged on {rel}",
                )

            serial_donors = sorted((root_serial / "grt/donors").iterdir())
            parallel_donors = sorted((root_parallel / "grt/donors").iterdir())
            self.assertEqual([p.name for p in serial_donors], [p.name for p in parallel_donors])
            # Confirm both d0 and dtel donor sets were materialized and non-empty
            self.assertTrue(any(p.name.startswith("d0-") and p.suffix == ".fa" for p in serial_donors))
            self.assertTrue(any(p.name.startswith("dtel-") and p.suffix == ".fa" for p in serial_donors))
            for sp, pp in zip(serial_donors, parallel_donors, strict=True):
                self.assertGreater(sp.stat().st_size, 0)
                self.assertEqual(sp.read_bytes(), pp.read_bytes(), f"donor artifact diverged: {sp.name}")


if __name__ == "__main__":
    unittest.main()
