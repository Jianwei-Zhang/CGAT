"""Storage parity, bounded I/O, and producer-to-publication regression tests."""

import hashlib
import io
import mmap
import os
import random
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from server.tools.lgz_core.common import (
    iter_n_runs,
    read_fasta,
    reverse_complement,
    write_fasta,
)
from server.tools.lgz_core.source_store import (
    CHUNK,
    IndexedSourceCatalog,
    LazyDonorRecords,
)
from server.tools.lgz_core.stage_cache import fasta_bytes
from server.tools.lgz_core.stage_io import source_catalog


class SourceStoreTests(unittest.TestCase):
    def setUp(self):
        parent = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(parent)

    def store(self, *paths):
        return self.enterContext(IndexedSourceCatalog((p.stem, p, None) for p in paths))

    def test_wrapping_index_and_sequence_operations(self):
        for width in (60, 80, 337):
            for newline in (b"\n", b"\r\n"):
                for indexed in (True, False):
                    with self.subTest(width=width, newline=newline, indexed=indexed):
                        p = self.root / "a.fa"
                        dna = ("acgtnRY" * 49)[:337]
                        header = b">one description" + newline
                        p.write_bytes(
                            header
                            + newline.join(
                                dna[i : i + width].encode()
                                for i in range(0, len(dna), width)
                            )
                        )
                        fai = Path(str(p) + ".fai")
                        if indexed:
                            fai.write_text(
                                f"one\t337\t{len(header)}\t{width}\t{width + len(newline)}\n"
                            )
                        else:
                            fai.unlink(missing_ok=True)
                        with IndexedSourceCatalog([("a", p, None)]) as catalog:
                            key = "a", "one"
                            seq = catalog[key]
                            expected = read_fasta(p)[0][1]
                            with patch("os.pread", wraps=os.pread) as pread:
                                self.assertEqual(catalog.length(key), 337)
                                pread.assert_not_called()
                                self.assertEqual(
                                    seq[width - 2 : width], expected[width - 2 : width]
                                )
                                self.assertEqual(pread.call_args.args[1], 2)
                            for s in (
                                slice(None),
                                slice(None, None, -1),
                                slice(-2, -101, -1),
                                slice(-500, 79),
                                slice(3, 1),
                                slice(0, -1, -1),
                            ):
                                self.assertEqual(seq[s], expected[s])
                            self.assertEqual(seq[-1], expected[-1])
                            with self.assertRaises(IndexError):
                                _ = seq[len(seq)]
                            for method in ("find", "rfind", "startswith", "endswith"):
                                for needle in ("", "NRYA", "CG", "XYZ"):
                                    for start, end in [
                                        (0, None),
                                        (-8, -1),
                                        (338, 400),
                                        (80, 70),
                                    ]:
                                        self.assertEqual(
                                            getattr(seq, method)(needle, start, end),
                                            getattr(expected, method)(
                                                needle, start, end
                                            ),
                                        )
                            self.assertEqual(str(seq), expected)
                            self.assertEqual(seq.upper(), expected)
                            self.assertEqual(seq, expected)
                            self.assertEqual(
                                catalog.slice(key, 53, 202, "-"),
                                reverse_complement(expected[53:202]),
                            )
                            self.assertEqual(
                                catalog.sha256(key),
                                hashlib.sha256(expected.encode()).hexdigest(),
                            )
                            donors = LazyDonorRecords(
                                catalog,
                                [
                                    dict(
                                        fasta_record_name="d0",
                                        dataset_name="a",
                                        contig_name="one",
                                    )
                                ],
                            )
                            out = self.root / "out.fa"
                            write_fasta(out, donors.items())
                            self.assertEqual(
                                out.read_bytes(), fasta_bytes([("d0", expected)])
                            )
                            sink = io.StringIO()
                            catalog.write_record(key, "d0", sink)
                            self.assertEqual(sink.getvalue().encode(), out.read_bytes())

    def test_valid_sidecar_skips_stream_scan_and_stale_sidecar_cannot_swap_records(
        self,
    ):
        p = self.root / "a.fa"
        p.write_bytes(b">one\nAAA\n>two\nCCC\n")
        index = Path(str(p) + ".fai")
        index.write_text("one\t3\t5\t3\t4\ntwo\t3\t14\t3\t4\n")
        from server.tools.lgz_core import source_store

        with patch.object(
            source_store, "_scan", side_effect=AssertionError("unexpected FASTA scan")
        ):
            self.assertEqual(self.store(p)["a", "two"], "CCC")
        index.write_text("two\t3\t5\t3\t4\none\t3\t14\t3\t4\n")
        self.assertEqual(self.store(p)["a", "two"], "CCC")

    def test_forged_interior_geometry_is_not_random_access_authority(self):
        p = self.root / "a.fa"
        p.write_bytes(b">x\nAAAA\nC\nGTACTGC\nTTTT\n")
        Path(str(p) + ".fai").write_text("x\t16\t3\t4\t5\n")
        expected = read_fasta(p)[0][1]
        cat = self.store(p)
        self.assertEqual(
            cat.sha256(("a", "x")), hashlib.sha256(expected.encode()).hexdigest()
        )
        seq = cat["a", "x"]
        for i, base in enumerate(expected):
            self.assertEqual(seq[i : i + 1], base, i)
        self.assertEqual(seq[6:7], "T")

    def test_standalone_cr_fails_closed_in_header_and_sequence(self):
        p = self.root / "a.fa"
        for data in (b">x\rACGT\r>y\rRY\r", b">x\nAC\rGT\n"):
            p.write_bytes(data)
            with self.assertRaisesRegex(SystemExit, "standalone CR"):
                self.store(p)
        # A real CRLF that straddles the read limit is not a standalone CR.
        p.write_bytes(b">x\n" + b"A" * (CHUNK - 1) + b"\r\nC\n")
        self.assertEqual(self.store(p)["a", "x"][-2:], "AC")

    def test_cached_and_streaming_reads_reject_restored_mtime_and_relink(self):
        p = self.root / "a.fa"
        for change in ("overwrite", "symlink_to_moved_inode"):
            p.write_bytes(b">x\nACGT\n")
            seq = self.store(p)["a", "x"]
            self.assertEqual(seq[:], "ACGT")
            stamp = p.stat()
            if change == "overwrite":
                p.write_bytes(b">x\nTTTT\n")
                os.utime(p, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            else:
                moved = p.with_suffix(".moved")
                p.rename(moved)
                p.symlink_to(moved)
            self.assertEqual(p.stat().st_ino, stamp.st_ino)
            self.assertEqual(p.stat().st_mtime_ns, stamp.st_mtime_ns)
            for read in (lambda: seq[:], lambda: list(seq.iter_chunks(2))):
                with self.assertRaisesRegex(SystemExit, "source FASTA changed"):
                    read()

    def test_concurrent_hardlink_ctime_bump_does_not_fail_immutable_read(self):
        p = self.root / "immutable.fa"
        p.write_bytes(b">x\nACGTACGT\n")
        # Shared hardlinked assembly (nlink >= 2) tolerates sibling link/unlink ctime bumps.
        peer = self.root / "peer.fa"
        os.link(p, peer)
        seq = self.store(p)["immutable", "x"]
        self.assertEqual(seq[:], "ACGTACGT")
        alias = self.root / "alias.fa"
        os.link(p, alias)
        try:
            self.assertEqual(seq[:], "ACGTACGT")
            self.assertEqual("".join(seq.iter_chunks(4)), "ACGTACGT")
        finally:
            alias.unlink()
        self.assertEqual(seq[:], "ACGTACGT")
        peer.unlink()

    def test_strict_stream_verifies_digest_bound_at_indexing(self):
        p = self.root / "a.fa"
        p.write_bytes(b">x\nacgt\n")
        with patch.dict(os.environ, CGAT_STRICT_VERIFY="1"):
            for indexed in (False, True):
                if indexed:
                    Path(str(p) + ".fai").write_text("x\t4\t3\t4\t5\n")
                seq = self.store(p)["a", "x"]
                with patch("os.pread", side_effect=lambda fd, n, off: b"T" * n):
                    for strand in ("+", "-"):
                        with self.assertRaisesRegex(SystemExit, "digest changed"):
                            list(seq.iter_chunks(2, strand=strand))
                # A good verification pass cannot vouch for DIFFERENT bytes
                # returned by the reverse emission pass on a stale mount.
                with patch("os.pread", side_effect=[b"acgt", b"tttt"]):
                    with self.assertRaisesRegex(SystemExit, "digest changed"):
                        list(seq.iter_chunks(2, strand="-"))

    def test_strict_equality_authenticates_changed_right_operand(self):
        source, donor = self.root / "source.fa", self.root / "donor.fa"
        source.write_bytes(b">x\nACGT\n")
        donor.write_bytes(b">x\nTTTT\n")
        with (
            patch.dict(os.environ, CGAT_STRICT_VERIFY="1"),
            source.open("r+b") as f,
            mmap.mmap(f.fileno(), 0) as mapping,
        ):
            mapping[3:7] = b"ACGT"  # dirty the page before binding its stat and digest
            catalog = self.store(source, donor)
            before = source.stat()
            mapping[3:7] = b"TTTT"
            self.assertEqual(source.stat().st_ctime_ns, before.st_ctime_ns)
            with self.assertRaisesRegex(SystemExit, "digest changed"):
                _ = catalog["donor", "x"] == catalog["source", "x"]

    def test_partition_reads_source_once_and_rejects_corrupt_write_sink(self):
        from server.tools.lgz_core import repair_mummer as engine

        p = self.root / "a.fa"
        p.write_bytes(b">x\nACGT\n")
        partition = [("donor", self.store(p)["a", "x"])]
        original = engine.wrapped_fasta_sha256

        def corrupt(records, output):
            class Sink:
                def write(self, data):
                    return output.write(data.replace(b"ACGT", b"TTTT"))

            return original(records, Sink())

        with patch.object(engine, "wrapped_fasta_sha256", side_effect=corrupt) as emit:
            with self.assertRaisesRegex(SystemExit, "partition digest"):
                engine.prepare_mummer_inputs(self.root, [partition])
        emit.assert_called_once()
        cache = self.root / "grt/cache/step12/inputs/v1"
        self.assertEqual(list(cache.iterdir()), [])
        with patch("os.pread", wraps=os.pread) as reads:
            target = engine.prepare_mummer_inputs(self.root, [partition])[1]
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(target.path.read_bytes(), b">donor\nACGT\n")
        self.assertEqual(target.path.stat().st_mode & 0o777, 0o444)
        # There is no second source pass. A later edit cannot contaminate the
        # sealed target; trying to emit from the stale catalog still fails.
        st = p.stat()
        p.write_bytes(b">x\nTTTT\n")
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        with self.assertRaisesRegex(SystemExit, "source FASTA changed"):
            engine.prepare_mummer_inputs(self.root, [partition])
        self.assertEqual(list(cache.iterdir()), [target.path])
        self.assertEqual(
            target.sha256, hashlib.sha256(target.path.read_bytes()).hexdigest()
        )

    def test_overlap_probe_reads_only_oriented_endpoints(self):
        from server.tools.lgz_core.structural_support import OverlapSupport

        p = self.root / "a.fa"
        p.write_bytes(b">x\n" + b"A" * 100000 + b"\n>y\n" + b"T" * 100000 + b"\n")
        for strand in ("+", "-"):
            sources = self.store(p)
            seg = dict(
                dataset_name="a",
                orientation=strand,
                source_start=1,
                source_end=100000,
                segment_kind="source",
                length=100000,
            )
            with patch("os.pread", wraps=os.pread) as pread:
                proof = OverlapSupport(sources).prove(
                    dict(seg, contig_name="x"), dict(seg, contig_name="y"), 100, {}
                )
            self.assertEqual(proof["reason"], "low_complexity_overlap_or_flank")
            # x starts at byte 3, y at 100007. The overlap itself is only
            # requested from the right segment, as in the original proof.
            self.assertEqual(
                [(c.args[1], c.args[2]) for c in pread.call_args_list],
                [(100, 99803), (200, 100007)]
                if strand == "+"
                else [(100, 103), (200, 199807)],
            )

    def test_irregular_missing_index_empty_records_and_short_last_line(self):
        p = self.root / "a.fa"
        p.write_bytes(b">empty\n>a\n aca \n\ncc\nGGG\nAA\n>b\r\nca")
        catalog = self.store(p)
        self.assertEqual(
            {name: str(seq) for (_, name), seq in catalog.items()}, dict(read_fasta(p))
        )
        self.assertFalse(Path(str(p) + ".fai").exists())

    def test_parallel_eviction_and_close(self):
        paths = [self.root / f"d{i}.fa" for i in range(10)]
        dna = [
            random.Random(i).randbytes(255000).hex().upper() for i in range(len(paths))
        ]
        for path, text in zip(paths, dna):
            path.write_text(">same\n" + text)
        with patch.dict(os.environ, CGAT_SOURCE_CACHE_MB="1"):
            catalog = self.store(*paths)

        def read(seed):
            rng = random.Random(seed)
            for _ in range(80):
                ds = rng.randrange(len(paths))
                lo = rng.randrange(400000)
                size = rng.randrange(5000, 90000)
                self.assertEqual(
                    catalog[paths[ds].stem, "same"][lo : lo + size],
                    dna[ds][lo : lo + size],
                )

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(read, range(8)))
        reader = catalog._reader
        self.assertGreater(reader.size, 0)
        self.assertLessEqual(reader.size, CHUNK)
        self.assertLessEqual(len(reader.files), 8)
        a = catalog["d0", "same"]
        # Two 510 kB records fit. Refresh A, insert C, and prove B (not A)
        # was evicted by counting actual disk reads.
        b, c = catalog["d1", "same"], catalog["d2", "same"]
        with patch("os.pread", wraps=os.pread) as pread:
            _ = a[:], b[:], a[:], c[:]
            pread.reset_mock()
            _ = a[:]
            pread.assert_not_called()
            _ = b[:]
            pread.assert_called_once()
        self.assertLessEqual(reader.size, CHUNK)
        catalog.close()
        self.assertFalse(reader.files or reader.cache)
        with self.assertRaises(ValueError):
            _ = a[:3]

    def test_streaming_memory_and_cross_block_search(self):
        p = self.root / "long.fa"
        digest = hashlib.sha256()
        with p.open("wb") as f:
            f.write(b">long\n")
            for i in range(12):
                block = (
                    b"A" * (CHUNK - 50) + b"N" * 50
                    if i == 0
                    else b"N" * 150 + b"C" * (CHUNK - 150)
                    if i == 1
                    else b"G" * CHUNK
                )
                digest.update(block)
                f.write(block)
        tracemalloc.start()
        try:
            cat = self.store(p)
            seq = cat["long", "long"]
            self.assertEqual(cat.sha256(("long", "long")), digest.hexdigest())
            self.assertEqual(list(iter_n_runs(seq)), [(CHUNK - 50, CHUNK + 150)])
            from server.tools.lgz_core.flank_pairs import DonorGaps

            gaps = DonorGaps({"long": seq})
            self.assertTrue(gaps.crosses("long", CHUNK - 20, CHUNK + 80))
            self.assertFalse(gaps.crosses("long", CHUNK - 20, CHUNK + 79))
            with open(os.devnull, "w") as sink:
                cat.write_record(("long", "long"), "target", sink)

            self.assertLess(tracemalloc.get_traced_memory()[1], 7 * CHUNK)
        finally:
            tracemalloc.stop()
        self.assertEqual(seq.find("ANNN"), CHUNK - 51)
        self.assertEqual(seq.rfind("NG"), -1)
        self.assertEqual(seq.rfind("A" + "N" * 200 + "C"), CHUNK - 51)

    def test_tamper_on_cache_hit_and_reopen(self):
        for replace in (False, True):
            p = self.root / "a.fa"
            p.write_text(">id\nACG\n")
            seq = self.store(p)["a", "id"]
            self.assertEqual(seq[:], "ACG")
            if replace:
                tmp = p.with_suffix(".new")
                shutil.copy2(p, tmp)
                os.replace(tmp, p)
            else:
                p.write_text(">id\nTTTT\n")
            with self.assertRaisesRegex(SystemExit, "FASTA changed"):
                _ = seq[:]

    def test_locator_duplicate_and_eager_opt_out(self):
        from server.tests.test_grt_prepare_inputs import write_tsv

        root = self.root
        path = root / "metadata"
        p = root / "x.fa"
        fields = "dataset_name assembler assembler_version fasta_relpath fai_relpath self_alignment_available".split()
        dataset = dict.fromkeys(fields, "")
        dataset.update(dataset_name="a", fasta_relpath="x.fa", fai_relpath="x.fa.fai")
        write_tsv(path / "datasets.tsv", fields, [dataset])
        p.write_text(">one\nac\n")
        fields = ["dataset_name", "seq_name", "fasta_relpath"]
        write_tsv(
            path / "source_seq_locator.tsv",
            fields,
            [dict(zip(fields, ["a", "one", "x.fa"]))],
        )
        with patch.dict(os.environ, CGAT_EAGER_SOURCE_CATALOG="1"):
            self.assertIs(type(source_catalog(root)), dict)
        with patch.dict(os.environ, CGAT_EAGER_SOURCE_CATALOG="0"):
            with source_catalog(root) as sources:
                self.assertEqual(sources["a", "one"], "AC")
            p.write_text(">one\nAC\n>two\nGT\n")
            with self.assertRaisesRegex(SystemExit, "source_seq_locator"):
                source_catalog(root)
            p.write_text(">one\nAC\n>one\nGT\n")
            with self.assertRaisesRegex(SystemExit, "duplicate source"):
                source_catalog(root)

    def test_cold_step12_byte_parity(self):
        from server.tests.test_grt_repair_stages import GrtRepairStagesTests

        helper = GrtRepairStagesTests()
        root = self.root
        seed = helper.make_server(root / "seed")
        tools = helper.make_tools(root)
        work = root / "work"
        snapshots = []
        for mode in ("1", "0"):
            shutil.copytree(seed, work)
            env = dict(
                os.environ,
                CGAT_EAGER_SOURCE_CATALOG=mode,
                FAKE_GRT_MINIMAP_LOG=str(root / "map.log"),
                FAKE_GRT_MUMMER_LOG=str(root / "mum.log"),
            )
            # Full scope has no per-run elapsed_seconds screen telemetry bound
            # into its checkpoint. Compare the actual bytes of two cold runs.
            for stage in ("step1", "step2"):
                script = (
                    Path(__file__).resolve().parents[1] / "tools" / f"lgz_{stage}.py"
                )
                # Command receipts and show-coords headers include scratch names.
                # Hold only those names fixed inside this private test directory.
                launcher = (
                    "import itertools,sys,tempfile,runpy,os; "
                    "tempfile._name_sequence=map(str,itertools.count()); "
                    "sys.argv=sys.argv[1:]; sys.path.insert(0,os.path.dirname(sys.argv[0])); "
                    "runpy.run_path(sys.argv[0],run_name='__main__')"
                )
                cmd = [
                    sys.executable,
                    "-c",
                    launcher,
                    str(script),
                    "--server-dir",
                    str(work),
                    "--threads",
                    "1",
                    "--execution-profile",
                    "optimized" if stage == "step1" else "baseline",
                    f"--{stage}-mummer-scope",
                    "full",
                ]
                for tool, binary in tools.items():
                    cmd.extend(["--" + tool.replace("_", "-"), str(binary)])
                result = subprocess.run(cmd, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            files = [work / f"grt/q/q{i}.fa" for i in (1, 2)]
            for stage in ("step1", "step2"):
                files += [
                    work / f"grt/checkpoints/{stage}.json",
                    work / f"grt/evidence/{stage}/result.json",
                ]
            files += list((work / "grt/evidence").rglob("*candidates.tsv"))
            partitions = list((work / "grt/cache/step12/inputs/v1").glob("*.fa"))
            self.assertTrue(partitions)
            for path in partitions:
                self.assertEqual(
                    path.stem, hashlib.sha256(path.read_bytes()).hexdigest()
                )
            snapshots.append(
                {str(p.relative_to(work)): p.read_bytes() for p in files + partitions}
            )
            shutil.rmtree(work)
        for path in snapshots[0]:
            self.assertEqual(snapshots[0][path], snapshots[1][path], path)
        self.assertEqual(snapshots[0].keys(), snapshots[1].keys())

    def test_paired_publication(self):
        from server.tests.test_step2_structural_events import generated_dovetail_package

        snapshots = []
        for mode in ("1", "0"):
            with patch.dict(os.environ, CGAT_EAGER_SOURCE_CATALOG=mode):
                work = generated_dovetail_package(
                    self.root
                )  # includes validate_contract(publication=True)
            snapshots.append(
                [
                    (work / path).read_bytes()
                    for path in (
                        "grt/q/q1.fa",
                        "grt/q/q2.fa",
                        "grt/q/q3.fa",
                        "metadata/grt_events.jsonl",
                        "metadata/grt_final_path.json",
                    )
                ]
            )
            shutil.rmtree(work)
        self.assertEqual(*snapshots)
