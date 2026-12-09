"""Phase 3 anti-over-validation tests: fast stat/seal trust, escalation, strict audit, and 180 compat."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runtime_verification as rv
from lgz_core import common as lgz_common
from lgz_core import donor_assignment_policy as dap
from lgz_core import q0_publication as q0_pub
from lgz_core import reference_locality as ref_loc
from lgz_core import repair_structural
from lgz_core import stage_cache
from lgz_core import stage_io
from lgz_core import stage_metadata
from lgz_core.q0_sources import Q0EvidenceError
from lgz_core.source_store import open_sources
import refinement_commit
import refinement_read_subtraction as read_sub_mod
import self_alignment_batches as sab
import telomere_recipes


def _write_large_fasta(path: Path, header: str = "chr1", min_bytes: int = rv.FAST_STAT_MIN_BYTES + 65536) -> str:
    """Write a deterministic valid >=1 MiB FASTA without large memory spikes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = ("ACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGT\n")
    repeats = (min_bytes // len(line)) + 1
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(f">{header}\n")
        for _ in range(repeats):
            handle.write(line)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _flip_byte_same_stat(path: Path, offset: int, new_byte: bytes | None = None) -> None:
    """Tamper a single byte in-place while restoring exact original (atime_ns, mtime_ns)."""
    st = path.stat()
    raw = bytearray(path.read_bytes())
    cur = bytes(raw[offset : offset + 1])
    if new_byte is None or new_byte == cur:
        new_byte = b"G" if cur != b"G" else b"C"
    raw[offset : offset + 1] = new_byte
    path.write_bytes(bytes(raw))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


class SealedFileVerificationTests(unittest.TestCase):
    def test_verify_sealed_file_fast_hit_vs_stamp_mismatch_vs_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            fa = Path(tmp) / "large.fa"
            sha = _write_large_fasta(fa)
            stamp = rv.file_stat_stamp(fa)

            # 1. Matching stamp on >=1 MiB file skips hashing completely.
            with mock.patch.object(rv, "_default_sha256_file", side_effect=AssertionError("unexpected hash")):
                self.assertTrue(rv.verify_sealed_file(fa, sha, stamp=stamp, check_header=True))

            # 2. Legacy (stamp=None) on >=1 MiB file checks header/framing with zero hashing.
            with mock.patch.object(rv, "_default_sha256_file", side_effect=AssertionError("unexpected hash")):
                self.assertTrue(rv.verify_sealed_file(fa, sha, stamp=None, check_header=True))

            # 3. mtime_ns bump with identical bytes escalates to exact SHA-256 and passes.
            st = fa.stat()
            os.utime(fa, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            real_hash = mock.Mock(side_effect=lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest())
            self.assertTrue(rv.verify_sealed_file(fa, sha, stamp=stamp, check_header=True, hasher=real_hash))
            self.assertEqual(real_hash.call_count, 1)

            # 4. Size mismatch fails closed via escalation.
            with fa.open("ab") as handle:
                handle.write(b"A")
            self.assertFalse(rv.verify_sealed_file(fa, sha, stamp=stamp, check_header=True, hasher=real_hash))

            # 5. Same-size same-mtime subtle byte tamper is caught under strict=True and strict_audit().
            sha2 = _write_large_fasta(fa)
            stamp2 = rv.file_stat_stamp(fa)
            _flip_byte_same_stat(fa, 100, b"T")
            self.assertFalse(rv.verify_sealed_file(fa, sha2, stamp=stamp2, strict=True))
            with rv.strict_audit():
                self.assertFalse(rv.verify_sealed_file(fa, sha2, stamp=stamp2))

            # 6. Header corruption fails closed even with matching stamp.
            _flip_byte_same_stat(fa, 0, b"X")
            bad_stamp = rv.file_stat_stamp(fa)
            self.assertFalse(rv.verify_sealed_file(fa, sha2, stamp=bad_stamp, check_header=True))


class Q0AndDownstreamStageFastTrustTests(unittest.TestCase):
    def _build_large_prepared_workspace(self, parent: Path) -> Path:
        """Build a valid prepared schema-4 workspace whose FASTAs exceed FAST_STAT_MIN_BYTES."""
        from server.tests.test_q0_publication import complete_workspace, run_prepare
        from server.tests.test_q0_admission import EvidenceFixture

        # ~1.06 MiB single-contig primary assembly + reference (> 1 MiB threshold).
        seq = ("ACGTACGTTGCATGCA" * 68000)  # 1,088,000 bp > 1 MiB
        fixture = EvidenceFixture({"chr1": len(seq)})
        src = fixture.source("a", seq)
        fixture.ref(src, (0, len(seq)), (0, len(seq)))
        root = complete_workspace(fixture, parent)
        # Pad the PAF with comment/alignment lines? Keep valid PAF; source/ref/q0 FASTAs are >1 MiB.
        completed = run_prepare(root, threads=1)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return root

    def test_validate_prepared_q0_fast_skips_rehash_and_source_profile_and_escalates_on_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._build_large_prepared_workspace(Path(tmp))
            q0_path = root / "grt/q/q0.fa"
            ds_path = root / "data/datasets/a.fa"
            self.assertGreaterEqual(q0_path.stat().st_size, rv.FAST_STAT_MIN_BYTES)
            self.assertGreaterEqual(ds_path.stat().st_size, rv.FAST_STAT_MIN_BYTES)

            hashed_large: list[Path] = []
            real_sha = q0_pub.sha256_file

            def spy_sha(p):
                p = Path(p)
                if p.is_file() and p.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                    hashed_large.append(p.resolve())
                return real_sha(p)

            # 1. Default fast mode on sealed workspace: 0 multi-GB hashes, 0 source_profile, 0 open_sources.
            with (
                mock.patch.object(q0_pub, "sha256_file", side_effect=spy_sha),
                mock.patch.object(q0_pub, "source_profile", side_effect=AssertionError("source_profile replay")),
                mock.patch.object(q0_pub, "open_sources", side_effect=AssertionError("q0 reconstruction replay")),
            ):
                frozen = q0_pub.validate_prepared_q0(root)
            self.assertEqual(hashed_large, [])
            self.assertEqual(frozen["schema"], q0_pub.FREEZE_SCHEMA)

            # 2. Legacy 180 workspace compat (donor_freeze.json without input_stamps): still hits fast path!
            cp_path = root / "grt/checkpoints/donor_freeze.json"
            cp_orig = cp_path.read_bytes()
            status_path = root / "metadata/grt_stage_status.tsv"
            status_orig = status_path.read_bytes()
            try:
                cp = json.loads(cp_orig)
                cp.pop("input_stamps", None)
                cp_path.write_text(json.dumps(cp, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                rows = lgz_common.read_tsv(status_path)
                rows[0]["checkpoint_sha256"] = real_sha(cp_path)
                lgz_common.write_tsv(status_path, list(rows[0]), rows)
                with (
                    mock.patch.object(q0_pub, "sha256_file", side_effect=spy_sha),
                    mock.patch.object(q0_pub, "source_profile", side_effect=AssertionError("source_profile replay")),
                    mock.patch.object(q0_pub, "open_sources", side_effect=AssertionError("q0 reconstruction replay")),
                ):
                    q0_pub.validate_prepared_q0(root)
                self.assertEqual(hashed_large, [])
            finally:
                cp_path.write_bytes(cp_orig)
                status_path.write_bytes(status_orig)

            # 3. Tampering a >=1 MiB dataset FASTA (size/mtime mismatch) escalates and raises Q0EvidenceError.
            ds_orig = ds_path.read_bytes()
            ds_st = ds_path.stat()
            try:
                ds_path.write_bytes(ds_orig + b"A\n")
                with self.assertRaises(Q0EvidenceError):
                    q0_pub.validate_prepared_q0(root)
            finally:
                ds_path.write_bytes(ds_orig)
                os.utime(ds_path, ns=(ds_st.st_atime_ns, ds_st.st_mtime_ns))

            # 4. Same-size same-mtime subtle tamper of q0.fa is caught by verify_mode='strict' and strict_audit().
            q0_orig = q0_path.read_bytes()
            q0_st = q0_path.stat()
            try:
                _flip_byte_same_stat(q0_path, 50, b"T")
                with self.assertRaises(Q0EvidenceError):
                    q0_pub.validate_prepared_q0(root, verify_mode="strict")
                with rv.strict_audit(), self.assertRaises(Q0EvidenceError):
                    q0_pub.validate_prepared_q0(root)
            finally:
                q0_path.write_bytes(q0_orig)
                os.utime(q0_path, ns=(q0_st.st_atime_ns, q0_st.st_mtime_ns))

    def test_downstream_stage_metadata_and_load_q_paths_skip_large_rehash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._build_large_prepared_workspace(Path(tmp))
            recipe = lgz_common.read_tsv(root / "metadata/grt_recipe.tsv")[0]
            q_rows = [r for r in lgz_common.read_tsv(root / "metadata/grt_q_segments.tsv") if r["q_version"] == "q0"]
            sources = stage_io.source_catalog(root)
            self.addCleanup(sources.close)

            hashed_large: list[Path] = []
            real_sha = stage_metadata.sha256_file

            def spy_sha(p):
                p = Path(p)
                if p.is_file() and p.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                    hashed_large.append(p.resolve())
                return real_sha(p)

            with (
                mock.patch.object(stage_metadata, "sha256_file", side_effect=spy_sha),
                mock.patch.object(stage_metadata, "read_donor_fragments", side_effect=AssertionError("fragment rehash")),
                mock.patch.object(stage_metadata, "_verify_repair_sources", side_effect=AssertionError("source rehash")),
            ):
                _ds, _members, stage_row = stage_metadata.verify_donor_freeze(root, recipe, verify_fragments=True)
                frozen = stage_metadata.published_repair_freeze(root, stage_row, recipe, q_rows, sources, threads=1)
            self.assertEqual(hashed_large, [])
            self.assertEqual(frozen["schema"], q0_pub.FREEZE_SCHEMA)

            # load_q_paths skips 14.5 GB sequence_from_segment comparison on >=1 MiB Q FASTA by default...
            with mock.patch.object(stage_io, "sequence_from_segment", side_effect=AssertionError("base compare")):
                order, paths, records = stage_io.load_q_paths(root, "q0", q_rows, sources)
            self.assertEqual(order, ["chr1"])
            self.assertEqual(len(paths["chr1"]), 1)

            # ...but verify_sequences=True / strict_audit() still verifies every base and catches mismatch.
            bad_records = {"chr1": "T" + records["chr1"][1:]}
            with self.assertRaises(SystemExit):
                stage_io.load_q_paths(root, "q0", q_rows, sources, record_map=bad_records, verify_sequences=True)
            with rv.strict_audit(), self.assertRaises(SystemExit):
                stage_io.load_q_paths(root, "q0", q_rows, sources, record_map=bad_records)


class SinglePassFastaAndLocalityFastTests(unittest.TestCase):
    def test_write_fasta_and_sha256_and_checkpoint_precomputed_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seq = "ACGT" * 300_000  # 1.2 MiB
            p1 = root / "grt/q/q1.fa"
            p2 = root / "ref.fa"
            lgz_common.write_fasta(p2, [("chr1", seq)])
            expected_sha = hashlib.sha256(p2.read_bytes()).hexdigest()

            actual_sha = lgz_common.write_fasta_and_sha256(p1, [("chr1", seq)])
            self.assertEqual(actual_sha, expected_sha)
            self.assertEqual(p1.read_bytes(), p2.read_bytes())

            res = root / "grt/evidence/step1/result.json"
            res.parent.mkdir(parents=True, exist_ok=True)
            res.write_text('{"stage":"step1","input_fingerprint":"fp1"}\n', encoding="utf-8")

            hashed: list[Path] = []
            real_sha = stage_cache.sha256_file

            def spy(p):
                hashed.append(Path(p).resolve())
                return real_sha(p)

            with mock.patch.object(stage_cache, "sha256_file", side_effect=spy):
                cp_path = stage_cache.write_checkpoint(
                    root,
                    "step1",
                    "fp1",
                    {"k": "v"},
                    "grt/evidence/step1/result.json",
                    ["grt/evidence/step1/result.json", "grt/q/q1.fa"],
                    precomputed_hashes={"grt/q/q1.fa": actual_sha},
                )
            self.assertNotIn(p1.resolve(), hashed)
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
            self.assertEqual(cp["output_hashes"]["grt/q/q1.fa"], actual_sha)
            # Canonical step1.json stays timestamp-free for cold byte parity; stamps live in bound sidecar.
            self.assertNotIn("output_stamps", cp)
            sidecar_stamps = rv.read_stage_stamps(root, "step1", cp_path)
            self.assertEqual(sidecar_stamps["grt/q/q1.fa"], rv.file_stat_stamp(p1))

            # checkpoint_result hit skips hashing q1.fa when output_stamps matches.
            hashed.clear()
            with mock.patch.object(stage_cache, "sha256_file", side_effect=spy):
                loaded = stage_cache.checkpoint_result(root, "step1", "fp1")
            self.assertIsNotNone(loaded)
            self.assertNotIn(p1.resolve(), hashed)

    def test_workspace_locality_skips_large_paf_rehash_when_stamp_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "metadata").mkdir(parents=True)
            (root / "data/reference").mkdir(parents=True)
            (root / "runs/ds1_vs_ref").mkdir(parents=True)
            (root / "grt/checkpoints").mkdir(parents=True)

            ref_fa = root / "data/reference/ref.fa"
            ref_fa.write_text(">chr1\n" + "A" * 5000 + "\n", encoding="utf-8")
            (root / "data/reference/ref.fa.fai").write_text("chr1\t5000\t6\t5000\t5001\n", encoding="utf-8")
            (root / "metadata/reference.tsv").write_text(
                "reference_name\tspecies_name\tassembly_label\tfasta_relpath\tfai_relpath\n"
                "ref\tsp\tlbl\tdata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
                encoding="utf-8",
            )
            paf = root / "runs/ds1_vs_ref/result.paf"
            row = "c1\t5000\t0\t5000\t+\tchr1\t5000\t0\t5000\t5000\t5000\t60\ttp:A:P\tcg:Z:5000=\n"
            repeats = (rv.FAST_STAT_MIN_BYTES // len(row)) + 200
            paf.write_text(row * repeats, encoding="utf-8")
            paf_sha = hashlib.sha256(paf.read_bytes()).hexdigest()
            paf_stamp = rv.file_stat_stamp(paf)

            cp_path = root / "grt/checkpoints/donor_freeze.json"
            cp_doc = {
                "stage": "donor_freeze",
                "status": "success",
                "fingerprint_payload": {"inputs": [{"path": "runs/ds1_vs_ref/result.paf", "sha256": paf_sha}]},
                "input_stamps": {"runs/ds1_vs_ref/result.paf": paf_stamp},
            }
            cp_path.write_text(json.dumps(cp_doc), encoding="utf-8")
            cp_sha = hashlib.sha256(cp_path.read_bytes()).hexdigest()
            (root / "metadata/grt_stage_status.tsv").write_text(
                "stage\tq_input_version\tq_input_sha256\tq_output_version\tq_output_sha256\tdonor_set_id\tstatus\tcheckpoint_relpath\tcheckpoint_sha256\n"
                f"donor_freeze\tq0\t{'0'*64}\tq0\t{'0'*64}\td0\tsuccess\tgrt/checkpoints/donor_freeze.json\t{cp_sha}\n",
                encoding="utf-8",
            )

            inputs = [{"path": "runs/ds1_vs_ref/result.paf", "sha256": paf_sha}]
            hashed_paf: list[Path] = []
            real_sha = stage_io.sha256_file

            def spy(p):
                if Path(p).resolve() == paf.resolve():
                    hashed_paf.append(Path(p))
                return real_sha(p)

            with mock.patch.object(stage_io, "sha256_file", side_effect=spy):
                loc = ref_loc.workspace_locality(root, {("ds1", "c1"): 5000}, ["chr1"], inputs)
            self.assertEqual(hashed_paf, [])
            self.assertIn(("ds1", "c1"), loc.profiles)

            # Tampering PAF under strict_audit() must fail closed.
            _flip_byte_same_stat(paf, 10, b"9")
            with rv.strict_audit(), self.assertRaises(Q0EvidenceError):
                ref_loc.workspace_locality(root, {("ds1", "c1"): 5000}, ["chr1"], inputs)


class SelfBatchTelomereAndRefinementFastTests(unittest.TestCase):
    def test_self_alignment_batches_skip_large_rehash_and_keep_legacy_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            mmi = d / "target.mmi"
            log = d / "index.stderr.log"
            mmi.write_bytes(b"\x00" * (rv.FAST_STAT_MIN_BYTES + 4096))
            log.write_text("distinct minimizers: 10\n", encoding="utf-8")

            hashed_names: list[str] = []
            real_sab_sha = sab.sha256

            def spy_sab(p):
                hashed_names.append(Path(p).name)
                return real_sab_sha(p)

            with mock.patch.object(sab, "sha256", side_effect=spy_sab):
                sab.publish(d, "k1", ("target.mmi", "index.stderr.log"))
            self.assertEqual(hashed_names.count("target.mmi"), 1)
            hashed_names.clear()
            with mock.patch.object(sab, "sha256", side_effect=spy_sab):
                self.assertTrue(sab.valid_outputs(d, "k1", ("target.mmi", "index.stderr.log")))
            self.assertNotIn("target.mmi", hashed_names)

            # Legacy complete.json without output_stamps (real SHA-256 recorded on 180) still hits fast!
            legacy_marker = {
                "key": "k1",
                "outputs": {
                    "target.mmi": hashlib.sha256(mmi.read_bytes()).hexdigest(),
                    "index.stderr.log": hashlib.sha256(log.read_bytes()).hexdigest(),
                },
            }
            (d / "complete.json").write_text(json.dumps(legacy_marker), encoding="utf-8")
            with mock.patch.object(sab, "sha256", side_effect=lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()) as spy:
                self.assertTrue(sab.valid_outputs(d, "k1", ("target.mmi", "index.stderr.log")))
            # Only small log (<1 MiB) hashed, never multi-GB target.mmi!
            hashed_names = [Path(c.args[0]).name for c in spy.call_args_list]
            self.assertNotIn("target.mmi", hashed_names)

            # Pre-refactor self_alignment_batches.py hash remains in repair_structural compat list.
            self.assertIn(
                "915a56b2e307a2ed6c9bb1c2ac116b9dcaa7f15823ae3f79e746242581e7bc71",
                repair_structural._COMPAT_BATCH_RUNNER_SHAS,
            )

    def test_telomere_bam_pair_fast_stat_and_strict_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            bam = cwd / "reads.bam"
            bai = cwd / "reads.bam.bai"
            bam.write_bytes(b"\x1f\x8b\x08\x04" + b"\x00" * (rv.FAST_STAT_MIN_BYTES + 4096))
            bai.write_bytes(b"BAI\x01" + b"\x00" * 1024)
            marker = {
                "schema": telomere_recipes.BAM_READY_SCHEMA,
                "bam": "reads.bam",
                "bam_sha256": rv.fast_digest(bam),
                "bam_stat": rv.file_stat_stamp(bam),
                "bai": "reads.bam.bai",
                "bai_sha256": hashlib.sha256(bai.read_bytes()).hexdigest(),
                "bai_stat": rv.file_stat_stamp(bai),
            }
            (cwd / "reads.bam.ready").write_text(json.dumps(marker), encoding="utf-8")

            hashed_bam: list[Path] = []
            real_sha = telomere_recipes.sha256_file

            def spy(p):
                if Path(p).resolve() == bam.resolve():
                    hashed_bam.append(Path(p))
                return real_sha(p)

            with mock.patch.object(telomere_recipes, "sha256_file", side_effect=spy):
                telomere_recipes.verify_committed_bam_pair(cwd, "reads.bam")
            self.assertEqual(hashed_bam, [])

            # Size/mtime mismatch fails closed.
            st = bam.stat()
            os.utime(bam, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            with self.assertRaises(telomere_recipes.AlignmentCacheError):
                telomere_recipes.verify_committed_bam_pair(cwd, "reads.bam")

            # Legacy marker without bam_stat (real SHA-256 on 180) still passes fast framing check...
            os.utime(bam, ns=(st.st_atime_ns, st.st_mtime_ns))
            real_bam_sha = hashlib.sha256(bam.read_bytes()).hexdigest()
            legacy = {
                "schema": telomere_recipes.BAM_READY_SCHEMA,
                "bam": "reads.bam",
                "bam_sha256": real_bam_sha,
                "bai": "reads.bam.bai",
                "bai_sha256": marker["bai_sha256"],
            }
            (cwd / "reads.bam.ready").write_text(json.dumps(legacy), encoding="utf-8")
            with mock.patch.object(telomere_recipes, "sha256_file", side_effect=spy):
                telomere_recipes.verify_committed_bam_pair(cwd, "reads.bam")
            self.assertEqual(hashed_bam, [])

            # ...and strict_audit() catches same-size same-mtime tamper on BAM!
            _flip_byte_same_stat(bam, 100, b"\xff")
            with rv.strict_audit(), self.assertRaises(telomere_recipes.AlignmentCacheError):
                telomere_recipes.verify_committed_bam_pair(cwd, "reads.bam")

    def test_read_subtraction_baseline_and_refinement_commit_fast_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final_dir = root / "05_final/00_lgz"
            fa = final_dir / "assembly.fa"
            real_sha = _write_large_fasta(fa)
            prov = final_dir / "provenance.json"
            prov.write_text(
                json.dumps(
                    {
                        "schema": "cgat.lgz-baseline",
                        "schema_version": 1,
                        "binding": {"assembly_sha256": real_sha},
                    }
                ),
                encoding="utf-8",
            )
            ptr = root / ".runtime/refinement/lgz_baseline.json"
            ptr.parent.mkdir(parents=True, exist_ok=True)
            fstat = rv.file_stat_stamp(fa)
            ptr.write_text(
                json.dumps({"schema": "cgat.lgz-baseline-publication", "state": "committed", "fasta_stat": fstat}),
                encoding="utf-8",
            )

            # 1. _resolve_baseline_sha256 returns exact 64-hex SHA without hashing >=1 MiB assembly.fa.
            with mock.patch.object(read_sub_mod, "sha256_file", side_effect=AssertionError("unexpected hash")):
                resolved = read_sub_mod._resolve_baseline_sha256(fa)
            self.assertEqual(resolved, real_sha)

            # 2. refinement_commit.matches(..., fast=True) skips hashing >=1 MiB assembly.fa, still hashes provenance.json.
            expected_inv = {
                "files": {
                    "assembly.fa": real_sha,
                    "provenance.json": hashlib.sha256(prov.read_bytes()).hexdigest(),
                },
                "directories": [],
            }
            hashed: list[str] = []
            real_commit_digest = refinement_commit.digest

            def spy_commit(p):
                hashed.append(Path(p).name)
                return real_commit_digest(p)

            with mock.patch.object(refinement_commit, "digest", side_effect=spy_commit):
                self.assertTrue(
                    refinement_commit.matches(final_dir, expected_inv, fast=True, stamps={"assembly.fa": fstat})
                )
            self.assertEqual(hashed, ["provenance.json"])

            # 3. Same-size same-mtime tamper is caught by strict_audit() in both paths.
            _flip_byte_same_stat(fa, 64, b"T")
            with rv.strict_audit():
                self.assertNotEqual(read_sub_mod._resolve_baseline_sha256(fa), real_sha)
                self.assertFalse(
                    refinement_commit.matches(final_dir, expected_inv, fast=True, stamps={"assembly.fa": fstat})
                )

    def test_refinement_cache_and_source_evidence_fast_compat(self):
        import refinement_cache as ref_cache
        import refinement_source_evidence as src_ev

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa = root / "assembly.fa"
            real_sha = _write_large_fasta(fa)

            # 1. refinement_cache.checked_artifact skips hashing >=1 MiB FASTA in fast mode.
            with mock.patch.object(rv, "_default_sha256_file", side_effect=AssertionError("unexpected hash")):
                self.assertTrue(ref_cache.checked_artifact(root, "assembly.fa", real_sha))

            # 2. Pre-Phase-3 refinement_read_subtraction.py hash is retained for live 180 degap caches.
            self.assertIn(
                "5b84e851073f9130b54517ddab31a5317946af7227b0e62bab591326065b948d",
                ref_cache._COMPAT_ADAPTER_SHAS["refinement_read_subtraction.py"],
            )

            # 3. refinement_source_evidence.measurement_input skips hashing >=1 MiB source FASTA
            #    and verify_inputs accepts pre-Phase-3 common.py / refinement_source_evidence.py hashes.
            row = {"path": str(fa.absolute()), "resolved": str(fa.resolve(strict=True)), "sha256": real_sha}
            gens = dict(src_ev.generator_hashes())
            gens["lgz_core/common.py"] = "889831f7cb4580b5a2a0f7a241251782378b1d32fcded29e65a963bc09c99c5d"
            gens["refinement_source_evidence.py"] = "04d4c9ab9aca5098f6959bae400367ccfb6b77f77d7dc2af9eeaba0bee40d383"
            recipe = {"inputs": [row], "tools": {}, "generators": gens}
            with mock.patch.object(rv, "_default_sha256_file", side_effect=AssertionError("unexpected hash")):
                src_ev.verify_inputs(recipe)

            # Unknown/tampered generator hash still fails closed.
            bad_recipe = {"inputs": [row], "tools": {}, "generators": {**gens, "tel_scan.py": "0" * 64}}
            with self.assertRaises(ValueError):
                src_ev.verify_inputs(bad_recipe)

            # Same-size same-mtime tamper is caught by strict_audit() in both modules.
            _flip_byte_same_stat(fa, 64, b"T")
            with rv.strict_audit():
                self.assertFalse(ref_cache.checked_artifact(root, "assembly.fa", real_sha))
                with self.assertRaises(ValueError):
                    src_ev.verify_inputs(recipe)


if __name__ == "__main__":
    unittest.main()
