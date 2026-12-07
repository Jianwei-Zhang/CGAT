"""Storage parity, bounded I/O, and producer-to-publication regression tests."""

import hashlib
import io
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
