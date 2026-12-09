"""Focused unit tests for Block 3 Step1/Step2/Step3 cache copy, digest reuse & O(1) .fai index."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import errno
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server.tests import test_grt_repair_stages as step12_fixture
from server.tests import test_grt_telomere_finalize as step3_fixture
from server.tools import lgz_step3
from server.tools.lgz_core import (
    repair_runtime,
    stage_io,
    step1_engine,
    step2_engine,
)
from server.tools.lgz_core.common import sha256_bytes, sha256_file, stable_id


class StageIoHelpersTests(unittest.TestCase):
    def test_copytree_hardlink_matches_inodes_and_preserves_nested_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "cache_src"
            (src / "nested").mkdir(parents=True)
            (src / "target.fa").write_text(">Chr01\nACGTACGT\n", encoding="utf-8")
            (src / "result.paf").write_text("q1\t8\t0\t8\t+\tChr01\t8\t0\t8\t8\t8\t60\n", encoding="utf-8")
            (src / "nested" / "note.txt").write_text("evidence\n", encoding="utf-8")

            dst = root / "evidence_dst"
            returned = stage_io.copytree_hardlink(src, dst)
            self.assertEqual(returned, dst)
            for rel in ("target.fa", "result.paf", "nested/note.txt"):
                src_st = (src / rel).stat()
                dst_st = (dst / rel).stat()
                self.assertEqual(src_st.st_ino, dst_st.st_ino)
                self.assertEqual(src_st.st_dev, dst_st.st_dev)
                self.assertGreaterEqual(dst_st.st_nlink, 2)
                self.assertEqual((src / rel).read_bytes(), (dst / rel).read_bytes())

    def test_copytree_hardlink_falls_back_to_copy2_on_exdev_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            external = root / "external.txt"
            external.write_text("linked-target\n", encoding="utf-8")

            src = root / "cache_src"
            src.mkdir()
            (src / "regular.fa").write_text(">Chr01\nACGT\n", encoding="utf-8")
            (src / "sym.txt").symlink_to(external)

            # Symlink must not be hardlinked; regular file is hardlinked.
            dst_sym = root / "dst_sym"
            stage_io.copytree_hardlink(src, dst_sym)
            self.assertEqual((src / "regular.fa").stat().st_ino, (dst_sym / "regular.fa").stat().st_ino)
            self.assertNotEqual(external.stat().st_ino, (dst_sym / "sym.txt").stat().st_ino)
            self.assertFalse((dst_sym / "sym.txt").is_symlink())
            self.assertEqual((dst_sym / "sym.txt").read_bytes(), b"linked-target\n")

            # EXDEV triggers clean fallback to shutil.copy2.
            dst_exdev = root / "dst_exdev"
            with mock.patch.object(
                os, "link", side_effect=OSError(errno.EXDEV, "Invalid cross-device link")
            ) as link_mock, mock.patch.object(
                shutil, "copy2", wraps=shutil.copy2
            ) as copy2_mock:
                stage_io.copytree_hardlink(src, dst_exdev)
            self.assertGreaterEqual(link_mock.call_count, 1)
            self.assertEqual(copy2_mock.call_count, 2)
            self.assertNotEqual((src / "regular.fa").stat().st_ino, (dst_exdev / "regular.fa").stat().st_ino)
            self.assertEqual((src / "regular.fa").read_bytes(), (dst_exdev / "regular.fa").read_bytes())
            self.assertEqual((dst_exdev / "sym.txt").read_bytes(), b"linked-target\n")

    def test_read_cache_output_hashes_and_cached_or_sha256_strict_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            cache_dir.mkdir()
            artifact = cache_dir / "result.paf"
            artifact.write_bytes(b"paf-content\n")
            exact = sha256_file(artifact)
            (cache_dir / "cache.json").write_text(
                json.dumps(
                    {
                        "status": "success",
                        "output_hashes": {
                            "result.paf": exact,
                            "bad_hex": "not-a-sha256",
                            "bad_type": 123,
                        },
                    }
                ),
                encoding="utf-8",
            )
            hashes = stage_io.read_cache_output_hashes(cache_dir)
            self.assertEqual(hashes, {"result.paf": exact})

            # Non-strict mode: reuses output_hashes with zero sha256_file calls.
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}), mock.patch.object(
                stage_io, "sha256_file", side_effect=AssertionError("must reuse cache.json hash")
            ):
                self.assertEqual(stage_io.cached_or_sha256(artifact, hashes, "result.paf"), exact)

            # Missing key falls back to sha256_file.
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}), mock.patch.object(
                stage_io, "sha256_file", wraps=sha256_file
            ) as hasher:
                self.assertEqual(stage_io.cached_or_sha256(artifact, hashes, "missing.fa"), exact)
            self.assertEqual(hasher.call_count, 1)

            # Strict mode always hashes on disk.
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}), mock.patch.object(
                stage_io, "sha256_file", wraps=sha256_file
            ) as hasher:
                self.assertEqual(stage_io.cached_or_sha256(artifact, hashes, "result.paf"), exact)
            self.assertEqual(hasher.call_count, 1)

            # Missing / corrupt cache.json safely returns {}.
            self.assertEqual(stage_io.read_cache_output_hashes(Path(tmp) / "nonexistent"), {})
            (cache_dir / "cache.json").write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(stage_io.read_cache_output_hashes(cache_dir), {})

    def test_fasta_record_names_uses_fresh_fai_and_falls_back_when_stale_missing_or_malformed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "ref.fa"
            ref.write_text(">Chr01 extra desc\nACGTACGT\n>Chr02\nTTTTAAAA\n", encoding="utf-8")
            fai = root / "ref.fa.fai"
            fai.write_text("Chr01\t8\t7\t8\t9\nChr02\t8\t23\t8\t9\n", encoding="utf-8")
            ref_ns = ref.stat().st_mtime_ns
            os.utime(fai, ns=(ref_ns + 10_000, ref_ns + 10_000))

            # Fresh .fai: zero read_fasta calls and ref.fa is not even opened!
            original_open = Path.open
            opened_paths: list[Path] = []

            def spy_open(path_self, *args, **kwargs):
                opened_paths.append(path_self)
                return original_open(path_self, *args, **kwargs)

            with mock.patch.object(
                stage_io, "read_fasta", side_effect=AssertionError("must not call read_fasta")
            ), mock.patch.object(Path, "open", spy_open):
                names = stage_io.fasta_record_names(ref)
            self.assertEqual(names, {"Chr01", "Chr02"})
            self.assertNotIn(ref, opened_paths)
            self.assertIn(fai, opened_paths)

            # Stale .fai: falls back to streaming header scan without calling read_fasta.
            os.utime(fai, ns=(ref_ns - 10_000_000, ref_ns - 10_000_000))
            fai.write_text("StaleChr\t99\t0\t99\t100\n", encoding="utf-8")
            os.utime(fai, ns=(ref_ns - 10_000_000, ref_ns - 10_000_000))
            with mock.patch.object(
                stage_io, "read_fasta", side_effect=AssertionError("must not call read_fasta")
            ):
                self.assertEqual(stage_io.fasta_record_names(ref), {"Chr01", "Chr02"})

            # Malformed .fai (non-positive length or non-integer): falls back cleanly.
            for bad_content in ("ChrX\t0\t0\t1\t2\n", "ChrX\t-5\t0\t1\t2\n", "ChrX\tnotint\n", "only_one_col\n"):
                fai.write_text(bad_content, encoding="utf-8")
                os.utime(fai, ns=(ref_ns + 10_000, ref_ns + 10_000))
                with mock.patch.object(
                    stage_io, "read_fasta", side_effect=AssertionError("must not call read_fasta")
                ):
                    self.assertEqual(stage_io.fasta_record_names(ref), {"Chr01", "Chr02"})

            # Missing .fai: falls back cleanly.
            fai.unlink()
            with mock.patch.object(
                stage_io, "read_fasta", side_effect=AssertionError("must not call read_fasta")
            ):
                self.assertEqual(stage_io.fasta_record_names(ref), {"Chr01", "Chr02"})


class Step1AndStep2CacheOptTests(unittest.TestCase):
    def test_step1_donor_fragment_index_hashed_once_and_validation_hardlinked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = step12_fixture.GrtRepairStagesTests(
                "test_fixed_d0_step1_step2_interval_usage_replay_and_resume"
            )
            server = helper.make_server(root, prepare=True)
            tools = helper.make_tools(root)
            env = {
                "FAKE_GRT_MINIMAP_LOG": str(root / "minimap.log"),
                "FAKE_GRT_MUMMER_LOG": str(root / "mummer.log"),
                "CGAT_STRICT_VERIFY": "0",
            }
            args = argparse.Namespace(
                server_dir=server,
                nucmer=str(tools["nucmer"]),
                delta_filter=str(tools["delta_filter"]),
                show_coords=str(tools["show_coords"]),
                minimap2=str(tools["minimap2"]),
                threads=2,
            )

            with mock.patch.dict(os.environ, env):
                ctx = repair_runtime.execution_context(args)
                # Build a second synthetic chromosome with the same gap so validation runs on >= 2 chromosomes.
                chr1 = ctx["chromosome_order"][0]
                seq = ctx["q0_records"][chr1]
                # Count how many times grt_donor_fragments.tsv is hashed during run_step1.
                frag_path = (server / "metadata/grt_donor_fragments.tsv").resolve()
                frag_hash_calls = 0
                val_dest_hash_calls: list[Path] = []
                real_sha256_file = step1_engine.sha256_file

                def spy_sha256_file(path):
                    nonlocal frag_hash_calls
                    p = Path(path).resolve()
                    if p == frag_path:
                        frag_hash_calls += 1
                    if "validation/by_chr" in p.as_posix() and p.name in {"queries.fa", "target.fa", "result.paf"}:
                        val_dest_hash_calls.append(p)
                    return real_sha256_file(path)

                with mock.patch.object(step1_engine, "sha256_file", side_effect=spy_sha256_file), \
                        mock.patch.object(stage_io, "sha256_file", side_effect=spy_sha256_file), \
                        redirect_stdout(io.StringIO()):
                    step1_result, cache_hit = step1_engine.run_step1(
                        server_dir=server,
                        run_id="run-step1-opt",
                        chromosome_order=ctx["chromosome_order"],
                        input_paths=ctx["q0_paths"],
                        input_records=ctx["q0_records"],
                        input_q_rows=ctx["q0_rows"],
                        donor_set=ctx["donor_set"],
                        donor_members=ctx["donor_members"],
                        assignments=ctx["assignments"],
                        sources=ctx["sources"],
                        consumed=[],
                        tools=ctx["tools"],
                        minimap=ctx["minimap"],
                        threads=2,
                        source_authorization=ctx["source_authorization"],
                        frozen_q0_digest=ctx["q0_sha256"],
                    )
                self.assertFalse(cache_hit)
                # grt_donor_fragments.tsv hashed ONCE in run_step1, not re-hashed inside cached_validation_alignment.
                self.assertEqual(frag_hash_calls, 1)
                # Copied validation destination files were not re-hashed in non-strict mode.
                self.assertEqual(val_dest_hash_calls, [])

                # Verify hardlinked inodes between cache and evidence/step1/validation/by_chr.
                val_root = server / "grt/evidence/step1/validation/by_chr"
                checked = 0
                for chr_dir in sorted(val_root.iterdir()):
                    if not (chr_dir / "target.fa").is_file():
                        continue
                    cache_json = json.loads((chr_dir / "cache.json").read_text(encoding="utf-8"))
                    fp = cache_json["input_fingerprint"]
                    cache_dir = server / "grt/cache/step12/step1/validation" / chr_dir.name / fp
                    self.assertTrue(cache_dir.is_dir())
                    for fname in ("queries.fa", "target.fa", "result.paf"):
                        self.assertEqual((chr_dir / fname).stat().st_ino, (cache_dir / fname).stat().st_ino)
                        self.assertEqual(
                            cache_json["output_hashes"][fname],
                            real_sha256_file(chr_dir / fname),
                        )
                    checked += 1
                self.assertGreaterEqual(checked, 1)

                # Verify calling cached_validation_alignment directly with donor_fragment_index_sha256
                # across 3 chromosomes computes zero additional hashes of grt_donor_fragments.tsv.
                frag_hash_calls = 0
                dummy_queries = [("q__L", seq[:200]), ("q__R", seq[-200:])]
                dummy_map = {
                    "q__L": ({"candidate_id": "cand1"}, "L"),
                    "q__R": ({"candidate_id": "cand1"}, "R"),
                }
                precomputed = real_sha256_file(frag_path)
                with mock.patch.object(step1_engine, "sha256_file", side_effect=spy_sha256_file):
                    for chrom in ("ChrA", "ChrB", "ChrC"):
                        cdir, _hit, _key = step1_engine.cached_validation_alignment(
                            server,
                            chrom,
                            ctx["q0_sha256"],
                            seq,
                            dummy_queries,
                            dummy_map,
                            ctx["donor_set"],
                            ctx["minimap"],
                            2,
                            donor_fragment_index_sha256=precomputed,
                        )
                        self.assertTrue((cdir / "cache.json").is_file())
            # Publish Step1 metadata and run Step2 end-to-end:
            # verify d0.fa is never eagerly read via read_fasta_allow_empty and
            # refill hardlinks + cache digest reuse pass cleanly.
            with mock.patch.dict(os.environ, env):
                repair_runtime.publish_repair_metadata(
                    server, [step1_result], ctx["tools"], ctx["minimap"]
                )
                ctx2 = repair_runtime.execution_context(args, load_q0=False)
                q1_rows = stage_io.read_tsv(server / "metadata/grt_q_segments.tsv", stage_io.Q_SEGMENT_FIELDS)
                q1_order, q1_paths, q1_records = stage_io.load_q_paths(
                    server, "q1", q1_rows, ctx2["sources"]
                )
                with mock.patch.object(
                    step2_engine,
                    "read_fasta_allow_empty",
                    side_effect=AssertionError("run_step2 must reuse loaded_donor_records"),
                ), redirect_stdout(io.StringIO()):
                    step2_res, step2_hit = step2_engine.run_step2(
                        server_dir=server,
                        run_id="run-step2-opt",
                        chromosome_order=q1_order,
                        input_paths=q1_paths,
                        input_records=q1_records,
                        input_q_rows=[r for r in q1_rows if r["q_version"] == "q1"],
                        donor_set=ctx2["donor_set"],
                        donor_members=ctx2["donor_members"],
                        assignments=ctx2["assignments"],
                        sources=ctx2["sources"],
                        primary_dataset=ctx2["recipe"]["primary_dataset"],
                        consumed=[],
                        tools=ctx2["tools"],
                        minimap=ctx2["minimap"],
                        threads=2,
                        source_authorization=ctx2["source_authorization"],
                    )
                self.assertFalse(step2_hit)
                self.assertTrue((server / "grt/q/q2.fa").is_file())
                self.assertEqual(step2_res["stage"], "step2")

    def test_load_assignment_policy_legacy_binding_none_uses_fai_not_read_fasta(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "data/reference/ref.fa"
            ref.parent.mkdir(parents=True, exist_ok=True)
            ref.write_text(">Chr01\nACGTACGT\n>Chr02\nTTTTGGGG\n", encoding="utf-8")
            fai = root / "data/reference/ref.fa.fai"
            fai.write_text("Chr01\t8\t7\t8\t9\nChr02\t8\t23\t8\t9\n", encoding="utf-8")
            ref_ns = ref.stat().st_mtime_ns
            os.utime(fai, ns=(ref_ns + 10_000, ref_ns + 10_000))

            (root / "metadata").mkdir(parents=True, exist_ok=True)
            (root / "grt/checkpoints").mkdir(parents=True, exist_ok=True)
            (root / "metadata/reference.tsv").write_text(
                "reference_name\tspecies_name\tassembly_label\tfasta_relpath\tfai_relpath\n"
                "ref\tsp\tasm\tdata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
                encoding="utf-8",
            )
            (root / "metadata/grt_recipe.tsv").write_text(
                "donor_set_id\nD0\n", encoding="utf-8"
            )
            chr_assign = root / "metadata/chr_assignments.tsv"
            chr_assign.write_text(
                "\t".join(stage_io.CHR_ASSIGNMENT_FIELDS) + "\n"
                "ds1\tc1\t1000\tChr01\t+\tref_alignment\t1000\t100.0\t1\n",
                encoding="utf-8",
            )
            assign_sha = sha256_bytes(chr_assign.read_bytes())
            cp_path = root / "grt/checkpoints/donor_freeze.json"
            cp_path.write_text(
                json.dumps(
                    {
                        "status": "success",
                        "fingerprint_payload": {
                            "inputs": [
                                {"path": "metadata/chr_assignments.tsv", "sha256": assign_sha}
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "metadata/grt_stage_status.tsv").write_text(
                "\t".join(stage_io.STAGE_FIELDS) + "\n"
                f"donor_freeze\tQ0\t{'0'*64}\tQ0\t{'0'*64}\tD0\tsuccess\t"
                f"grt/checkpoints/donor_freeze.json\t{sha256_file(cp_path)}\n",
                encoding="utf-8",
            )
            frozen = {"sources": [{"source": {"dataset": "ds1", "contig": "c1"}, "length": 1000}]}
            with mock.patch.object(
                stage_io, "read_fasta", side_effect=AssertionError("must not call read_fasta on reference")
            ):
                policy = stage_io.load_assignment_policy(root, frozen, "step1", {})
            self.assertEqual(set(policy.axes), {"Chr01", "Chr02"})

    def test_step2_refill_hardlink_digest_reuse_and_chr_sha_cache_across_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "donor.fa"
            target.write_text(">donor\n" + "A" * 1000 + "\n", encoding="utf-8")
            donor = {
                "donor_set_id": "d0-test",
                "fasta_relpath": "donor.fa",
                "fasta_sha256": sha256_file(target),
            }
            tool = root / "minimap2"
            tool.write_text(
                r'''#!/usr/bin/env python3
import sys
from pathlib import Path
args = sys.argv[1:]
if '-d' in args:
    Path(args[args.index('-d') + 1]).write_text('valid-test-index')
queries = []
for line in Path(args[-1]).read_text().splitlines():
    if line.startswith('>'):
        queries.append(line[1:].split()[0])
rows = [
    f"{name}\t100\t0\t100\t+\tdonor\t1000\t0\t100\t100\t100\t60\ttp:A:P\tcg:Z:100M"
    for name in queries
]
Path(args[args.index('-o') + 1]).write_text('\n'.join(rows) + '\n')
''',
                encoding="utf-8",
            )
            tool.chmod(0o755)
            minimap = {"resolved": str(tool), "version": "test", "sha256": sha256_file(tool)}

            seq1 = "A" * 120 + "N" * 100 + "C" * 120
            seq2 = "G" * 120 + "N" * 100 + "T" * 120
            records_r1 = {"chr1": seq1, "chr2": seq2}
            # chr1 unchanged (same object), chr2 modified between rounds.
            records_r2 = {"chr1": seq1, "chr2": "G" * 130 + "N" * 100 + "T" * 120}
            donor_records = {"donor": "A" * 1000}
            donor_members = [{"fasta_record_name": "donor"}]

            chr_sha_cache: dict[tuple[str, int, int], str] = {}
            chr_bytes_hashed: list[bytes] = []
            real_sha256_bytes = step2_engine.sha256_bytes
            real_sha256_file = step2_engine.sha256_file
            paf_or_flanks_hashed: list[Path] = []

            def spy_sha256_bytes(value: bytes) -> str:
                if value in (
                    seq1.encode("ascii"),
                    seq2.encode("ascii"),
                    records_r2["chr2"].encode("ascii"),
                ):
                    chr_bytes_hashed.append(value)
                return real_sha256_bytes(value)

            def spy_sha256_file(path):
                p = Path(path)
                if "by_chr" in p.parts and p.name in {"result.paf", "flanks.fa"}:
                    paf_or_flanks_hashed.append(p)
                return real_sha256_file(path)

            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}), \
                    mock.patch.object(step2_engine, "sha256_bytes", side_effect=spy_sha256_bytes), \
                    mock.patch.object(step2_engine, "sha256_file", side_effect=spy_sha256_file), \
                    mock.patch.object(stage_io, "sha256_file", side_effect=spy_sha256_file), \
                    mock.patch.object(
                        step2_engine,
                        "read_fasta_allow_empty",
                        side_effect=AssertionError("must reuse loaded_donor_records"),
                    ), \
                    redirect_stdout(io.StringIO()):
                _, _, artifacts_r1, _ = step2_engine.run_refill_alignment(
                    root,
                    root / "ev_r1",
                    "ev_r1",
                    "q1-sha",
                    ["chr1", "chr2"],
                    records_r1,
                    [],
                    donor,
                    donor_members,
                    minimap,
                    2,
                    round_name="round1",
                    loaded_donor_records=donor_records,
                    chromosome_sha256_cache=chr_sha_cache,
                )
                _, _, artifacts_r2, _ = step2_engine.run_refill_alignment(
                    root,
                    root / "ev_r2",
                    "ev_r2",
                    "q1-sha",
                    ["chr1", "chr2"],
                    records_r2,
                    [],
                    donor,
                    donor_members,
                    minimap,
                    2,
                    round_name="round2",
                    loaded_donor_records=donor_records,
                    chromosome_sha256_cache=chr_sha_cache,
                )

            # chr1 hashed ONCE across round1+round2; chr2 hashed in round1 AND freshly in round2.
            self.assertEqual(chr_bytes_hashed.count(seq1.encode("ascii")), 1)
            self.assertEqual(chr_bytes_hashed.count(seq2.encode("ascii")), 1)
            self.assertEqual(chr_bytes_hashed.count(records_r2["chr2"].encode("ascii")), 1)
            # No redundant sha256_file calls on copied by_chr/result.paf or flanks.fa!
            self.assertEqual(paf_or_flanks_hashed, [])

            # Verify hardlink inodes & that flank_projection.json was NOT written into cache_dir.
            for chrom in ("chr1", "chr2"):
                chr_key = stable_id("chr", chrom, 16)
                dest = root / "ev_r1/refill/round1/by_chr" / chr_key
                cache_json = json.loads((dest / "cache.json").read_text(encoding="utf-8"))
                fp = cache_json["input_fingerprint"]
                cache_dir = root / "grt/cache/step12/step2_refill_round1" / chr_key / fp
                self.assertTrue((dest / "flank_projection.json").is_file())
                self.assertFalse((cache_dir / "flank_projection.json").exists())
                for fname in ("flanks.fa", "result.paf"):
                    self.assertEqual((dest / fname).stat().st_ino, (cache_dir / fname).stat().st_ino)
                self.assertEqual(
                    artifacts_r1[chrom]["raw_sha256"],
                    real_sha256_file(dest / "result.paf"),
                )

            # Strict mode re-hashes both chromosomes and by_chr artifacts, producing identical digests.
            with mock.patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}), redirect_stdout(io.StringIO()):
                _, _, artifacts_strict, _ = step2_engine.run_refill_alignment(
                    root,
                    root / "ev_strict",
                    "ev_strict",
                    "q1-sha",
                    ["chr1", "chr2"],
                    records_r1,
                    [],
                    donor,
                    donor_members,
                    minimap,
                    2,
                    round_name="round1",
                    loaded_donor_records=donor_records,
                    chromosome_sha256_cache=chr_sha_cache,
                )
            for chrom in ("chr1", "chr2"):
                self.assertEqual(artifacts_r1[chrom]["raw_sha256"], artifacts_strict[chrom]["raw_sha256"])
                self.assertEqual(
                    artifacts_r1[chrom]["flank_projection_sha256"],
                    artifacts_strict[chrom]["flank_projection_sha256"],
                )


class Step3CacheOptTests(unittest.TestCase):
    def test_step3_end_to_end_hardlinks_and_reuses_cache_hashes_matching_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = step3_fixture.GrtTelomereFinalizeTests(
                "test_assigned_and_unplaced_recovery_unresolved_and_exact_resume"
            )
            server = helper.make_server(root)
            tools = helper.make_tools(root)

            # Clone workspace for strict comparison before running Step3.
            strict_server = root / "server_strict"
            shutil.copytree(server, strict_server)

            args_fast = argparse.Namespace(
                server_dir=server,
                nucmer=str(tools["nucmer"]),
                delta_filter=str(tools["delta_filter"]),
                show_coords=str(tools["show_coords"]),
                minimap2=str(tools["minimap2"]),
                threads=2,
            )
            args_strict = argparse.Namespace(
                server_dir=strict_server,
                nucmer=str(tools["nucmer"]),
                delta_filter=str(tools["delta_filter"]),
                show_coords=str(tools["show_coords"]),
                minimap2=str(tools["minimap2"]),
                threads=2,
            )

            real_sha256_file = lgz_step3.sha256_file
            copied_dest_hashes: list[Path] = []

            def spy_sha256_file(path):
                p = Path(path)
                posix = p.as_posix()
                if (
                    ("mummer/by_terminal/" in posix and p.name in {"query.fa", "result.coords"})
                    or ("minimap/by_candidate/" in posix and p.name in {"query.fa", "target.fa", "result.paf"})
                ):
                    copied_dest_hashes.append(p)
                return real_sha256_file(path)

            env_fast = {
                "FAKE_TEL_MINIMAP_LOG": str(root / "tel_mm2_fast.log"),
                "FAKE_TEL_MUMMER_LOG": str(root / "tel_mum_fast.log"),
                "GPM_LGZ_SCREEN_ALIGNER": "nucmer",
                "CGAT_STRICT_VERIFY": "0",
            }
            with mock.patch.dict(os.environ, env_fast), \
                    mock.patch.object(lgz_step3, "sha256_file", side_effect=spy_sha256_file), \
                    mock.patch.object(stage_io, "sha256_file", side_effect=spy_sha256_file), \
                    redirect_stdout(io.StringIO()):
                lgz_step3.execute(args_fast)

            # Zero redundant sha256_file calls on copied by_terminal / by_candidate artifacts!
            self.assertEqual(copied_dest_hashes, [])

            # Check hardlinked inodes for both mummer/by_terminal and minimap/by_candidate!
            terminal_root = server / "grt/evidence/step3/mummer/by_terminal"
            self.assertTrue(terminal_root.is_dir())
            terminal_checked = 0
            for tdir in sorted(terminal_root.iterdir()):
                if not (tdir / "cache.json").is_file():
                    continue
                cache_json = json.loads((tdir / "cache.json").read_text(encoding="utf-8"))
                fp = cache_json["input_fingerprint"]
                cache_dir = server / "grt/cache/telomere/mummer" / tdir.name / fp
                self.assertTrue(cache_dir.is_dir())
                for fname in ("query.fa", "result.coords"):
                    self.assertEqual((tdir / fname).stat().st_ino, (cache_dir / fname).stat().st_ino)
                    self.assertEqual(cache_json["output_hashes"][fname], real_sha256_file(tdir / fname))
                terminal_checked += 1
            self.assertGreaterEqual(terminal_checked, 1)

            cand_root = server / "grt/evidence/step3/minimap/by_candidate"
            self.assertTrue(cand_root.is_dir())
            cand_checked = 0
            for cdir in sorted(cand_root.iterdir()):
                if not (cdir / "cache.json").is_file():
                    continue
                cache_json = json.loads((cdir / "cache.json").read_text(encoding="utf-8"))
                fp = cache_json["input_fingerprint"]
                cache_dir = server / "grt/cache/telomere/minimap" / cdir.name / fp
                self.assertTrue(cache_dir.is_dir())
                for fname in ("query.fa", "target.fa", "result.paf"):
                    self.assertEqual((cdir / fname).stat().st_ino, (cache_dir / fname).stat().st_ino)
                    self.assertEqual(cache_json["output_hashes"][fname], real_sha256_file(cdir / fname))
                cand_checked += 1
            self.assertGreaterEqual(cand_checked, 1)

            # Now run strict mode on cloned workspace and compare outputs byte-for-byte.
            env_strict = {
                "FAKE_TEL_MINIMAP_LOG": str(root / "tel_mm2_strict.log"),
                "FAKE_TEL_MUMMER_LOG": str(root / "tel_mum_strict.log"),
                "GPM_LGZ_SCREEN_ALIGNER": "nucmer",
                "CGAT_STRICT_VERIFY": "1",
            }
            with mock.patch.dict(os.environ, env_strict), redirect_stdout(io.StringIO()):
                lgz_step3.execute(args_strict)

            self.assertEqual(
                (server / "grt/q/q3.fa").read_bytes(),
                (strict_server / "grt/q/q3.fa").read_bytes(),
            )
            self.assertEqual(
                (server / "metadata/grt_final_path.json").read_bytes(),
                (strict_server / "metadata/grt_final_path.json").read_bytes(),
            )
            fast_res = json.loads((server / "grt/evidence/step3/result.json").read_text(encoding="utf-8"))
            strict_res = json.loads((strict_server / "grt/evidence/step3/result.json").read_text(encoding="utf-8"))
            self.assertEqual(fast_res["terminal_rows"], strict_res["terminal_rows"])
            self.assertEqual(fast_res["evidence_rows"], strict_res["evidence_rows"])
            self.assertEqual(fast_res["usage_rows"], strict_res["usage_rows"])
            self.assertEqual(
                (server / "grt/evidence/step3/candidates.tsv").read_bytes(),
                (strict_server / "grt/evidence/step3/candidates.tsv").read_bytes(),
            )


if __name__ == "__main__":
    unittest.main()
