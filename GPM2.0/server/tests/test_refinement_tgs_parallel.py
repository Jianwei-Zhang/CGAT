"""Raw PAF qualification, not a genome-scale performance benchmark."""
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"tools"))
import refinement_tgs_units as tgs
from workspace_layout import initialize_workspace

SERIAL = "0079df6092b81d9d14eade287740ceddbb741a8f6c2d3a0687d2f1170df016d8"
NAIVE = "15e1b16228facc657910c324e58e14db75088f8483b362898f1ac74a425341bb"


def fasta(path, records):
    path.write_text("".join(f">{name}\n{seq}\n" for name, seq in records))


class ParallelTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        initialize_workspace(self.root)
        self.real = Path(shutil.which("minimap2") or "/missing-minimap2")
        self.target, self.query = self.root/"t.fa", self.root/"q.fa"
        self.out = self.root/"trial"
        self.out.mkdir()
        rng = random.Random(445)
        def dna(n):
            return "".join(rng.choices("ACGT", k=n))
        self.a, self.b = dna(11000), dna(11000)
        self.c, self.d = (dna(101)*110)[:11000], (dna(107)*104)[:11000]
        fasta(self.target, zip("abcd", (self.a, self.b, self.c, self.d)))
        fasta(self.query, [("q", dna(2200)+self.c[:5000]+dna(2200)), ("q2", self.a[:6000])])

    def qualified(self):
        if not self.real.exists() or tgs.digest(self.real) != tgs.MM_SHA:
            self.skipTest("requires the SHA-qualified minimap2 executable")

    def argv(self, limit="20k", threads=4):
        return ["-x", "asm20", "-I", limit, "-f", "0.005", "-t", str(threads), str(self.target), str(self.query)]

    def binding(self, argv):
        return dict(unit=dict(argv=argv, binary=str(self.real), binary_sha256=tgs.MM_SHA,
                              program="minimap2", stdout="tgs.fill.paf"),
                    inputs={str(i): tgs.file_fact(Path(p))[0] for i, p in enumerate(argv[-2:])})

    def native(self, argv):
        result = subprocess.run([self.real, *argv], capture_output=True, check=True)
        return result.stdout, list(map(int, re.findall(rb"mid_occ = (\d+)", result.stderr)))

    def trial(self, argv, expected, run=None):
        self.qualified()
        binding = self.binding(argv)
        serial, occ = self.native(argv)
        single = list(argv)
        single[single.index("-t")+1] = "1"
        self.assertEqual(self.native(single), (serial, occ))
        merged = self.out/"merged"
        m = tgs.run_parts(self.real, argv, binding, self.out, merged, 2, tgs.index_limit(argv), run)
        self.assertEqual(merged.read_bytes(), serial)
        self.assertEqual(m["stdout_sha256"], expected)
        self.assertEqual([r["mid_occ"] for r in m["parts"]], occ)
        return m

    def test_exact_drift_negative_control(self):
        self.qualified()
        argv = self.argv()
        naive, independent = b"", []
        for i, seqs in enumerate(((self.a, self.b), (self.c, self.d))):
            part = self.out/f"naive{i}"
            fasta(part, zip("ab" if not i else "cd", seqs))
            raw, occ = self.native([*argv[:-2], str(part), argv[-1]])
            naive += raw
            independent += occ
        self.assertEqual(independent, [50, 110])
        self.assertEqual(len(naive.splitlines()), 52)
        self.assertEqual(hashlib.sha256(naive).hexdigest(), NAIVE)
        m = self.trial(argv, SERIAL)
        self.assertEqual(len((self.out/"merged").read_bytes().splitlines()), 52)
        self.assertEqual(m["parts"][1]["argv"][6], "50")

    def test_equality_overshoot_eof_duplicates_and_empty_parts(self):
        fasta(self.target, zip(["dup"]*4 + ["z", "z", "dup"], [self.a[:3000], self.b[:3000], self.a[:6000],
              self.c[:6500], self.d[:5999], self.d[:3], self.b[:1000]]))
        fasta(self.query, [("dup", self.a[:3000]), ("dup", self.b[:3000])])
        # Force later native output to finish first. The merge must not use
        # completion order or either (non-unique) sequence name as its key.
        later_done = threading.Event()
        def reversed_finish(cmd, req, out, err):
            i = int(req["attempt"].rsplit(":", 1)[1])
            if i == 1:
                self.assertTrue(later_done.wait(5))
            rc = subprocess.run(cmd, stdout=out, stderr=err).returncode
            if i == 2:
                later_done.set()
            return rc
        m = self.trial(self.argv("6k"), "bc108f3112669aa1335757863f5ac4c784bbaf02662e5a06764f8b32b9ceace9",
                       run=reversed_finish)
        self.assertEqual([r["records"] for r in m["parts"]], [3, 1, 2, 1])
        self.assertEqual([r["paf_bytes"] == 0 for r in m["parts"]], [False, True, True, False])

    def test_propagates_nonfloor_cutoff(self):
        fasta(self.target, zip(["z"]*3, [self.c, self.d, self.a]))
        fasta(self.query, [("q", self.c[:3000])])
        m = self.trial(self.argv("6k"), "ef888172688a493a5d9c92bae50aa13087102c917fb08e464dba852a6f322da4")
        self.assertEqual(m["mid_occ"], 110)

    def test_gate_never_writes_before_fallback(self):
        self.qualified()
        p = self.out/"untouched"
        def attempt(argv=None, **env):
            args = argv or self.argv()
            with patch.dict(os.environ, dict(CGAT_TGS_PARALLEL_PARTS="2", **env), clear=True):
                result = tgs.parallel_command(self.real, args, self.binding(args), self.out, p, lambda: None)
            self.assertIsNone(result)
            self.assertFalse(p.exists())
            self.assertEqual(list(self.out.iterdir()), [])
        for flags in (["-x", "ava-ont", *self.argv()[2:]], [*self.argv()[:5], "50,500", *self.argv()[6:]],
                      ["-K", "1k", *self.argv()[2:]]):
            attempt(flags)
        attempt(["-a", *self.argv()])
        attempt(["--split-prefix", "foo", *self.argv()])
        attempt(["-c", *self.argv()])
        attempt(self.argv("2G"))
        attempt(CGAT_RESOURCE_BROKER="/does-not-exist")
        with patch.object(tgs, "native_cutoff", side_effect=tgs.SerialOnly):
            attempt()
        with patch.object(tgs, "MM_VERSION", "unqualified"):
            attempt()
        with patch.object(tgs, "MM_SHA", "unqualified"):
            argv = self.argv()
            binding = self.binding(argv)
            binding["unit"]["binary_sha256"] = "not-qualified"
            with patch.dict(os.environ, CGAT_TGS_PARALLEL_PARTS="2"):
                self.assertIsNone(tgs.parallel_command(self.real, argv, binding, self.out, p, lambda: None))
        with patch.object(tgs.shutil, "disk_usage", return_value=shutil.disk_usage(self.root)._replace(free=0)):
            attempt()
        # Denial after first part has produced valid PAF still cannot leak it.
        def late_denial(cmd, req, out, err):
            if cmd[cmd.index("-f")+1] != "0.005":
                raise tgs.SerialOnly
            return subprocess.run(cmd, stdout=out, stderr=err).returncode
        with patch.object(tgs, "broker_runner", return_value=late_denial):
            attempt()
        # File size > I yet one exact native part (equality consumes the next record).
        fasta(self.target, [("a", self.a[:6000]), ("b", self.b[:5])])
        attempt(self.argv("6k"))

    def test_input_formats_and_snapshot(self):
        for raw in (b"@q\nAAA\n+\n!!!\n", b"\x1f\x8b", b"MMI\2", b">x\nA C\n", b">\nAG\n"):
            self.target.write_bytes(raw)
            with self.assertRaises(tgs.SerialOnly):
                tgs.fasta_parts(self.target, 1, tgs.file_fact(self.target)[0])
        self.target.write_bytes(b">dup info\r\nAC\r\nGT\r\n>dup\r\nA\n>z\nC")
        parts = tgs.fasta_parts(self.target, 4, tgs.file_fact(self.target)[0])
        self.assertEqual([r["bases"] for r in parts], [6])
        with self.assertRaises(tgs.PathError):
            tgs.fasta_parts(self.target, 4, {"sha256": "wrong", "bytes": 0})

    def test_multiple_minibatches_before_next_part(self):
        fasta(self.target, [("r", "A"*n) for n in (3, 3, 2, 2, 3)])
        with patch.object(tgs, "INDEX_MINI_BATCH", 3):
            parts = tgs.fasta_parts(self.target, 6, tgs.file_fact(self.target)[0])
        # Lengths 3+3 reach equality. 2+2 must finish the NEXT mini-batch,
        # not split after the first 2 when the outer counter first exceeds 6.
        self.assertEqual([(r["bases"], r["records"]) for r in parts], [(10, 4), (3, 1)])

    def test_broker_supervised_native_parts(self):
        self.qualified()
        try:
            from dynamic_resources import ResourceLedger
            from resource_broker import ResourceBroker
        except ImportError:
            self.skipTest("requires the shared broker branch")
        from lgz_core.job_headroom import FastSample
        def sample():
            return FastSample(time.monotonic(), *([16 << 30]*4), 0, "fixture")
        journal = self.root/"journal"
        ledger = ResourceLedger(4, sampler=sample)
        with ResourceBroker(ledger, runtime_dir=self.root/"broker", journal_path=journal) as broker:
            with patch.dict(os.environ, broker.env_overlay("gap.tgsgapcloser:fixture")):
                self.trial(self.argv(), SERIAL, run=tgs.broker_runner())
            self.assertEqual(ledger.snapshot()["active_leases"], 0)
        ops = [json.loads(line)["op"] for line in journal.read_text().splitlines()]
        for op in ("grant", "started", "finished"):
            self.assertEqual(ops.count(op), 2)

    def test_unit_publish_replay_and_tamper(self):
        self.qualified()
        def execute(i):
            rid = str(i)*32
            base = tgs.automatic_dir(self.root, "tgsgapcloser")
            jobs, native = base/"02_jobs"/rid, base/"03_native"/rid
            jobs.mkdir(parents=True); native.mkdir(parents=True)
            helpers = tgs.helper_hashes("tgsgapcloser")
            req = dict(schema="cgat.native-refinement-launch", run_id=rid, tool="tgsgapcloser", root=str(self.root),
                       jobs=str(jobs), cwd=str(native), helpers=helpers, input_snapshots={},
                       session=dict(threads=4, helpers=helpers, native_binding={}),
                       command=["bash", str(self.real.parent/"tgsgapcloser"), "--ne", "--output", str(native/"tgs")])
            tgs.seal(jobs/tgs.REQUEST, req)
            tgs.TgsUnits(req, create=True)
            tgs.seal(jobs/tgs.OWNER, dict(status="running", run_id=rid, request_sha256=tgs.digest(jobs/tgs.REQUEST),
                                         pid=os.getpid(), start=tgs.process_identity(os.getpid())))
            with (native/"tgs.fill.paf").open("wb") as out, (native/"map.log").open("wb") as log:
                proc = subprocess.run([sys.executable, "-IB", tgs.__file__, "--request", jobs/tgs.REQUEST,
                                       "--program", "minimap2", "--", *self.argv()], cwd=native,
                                      env=dict(os.environ, CGAT_TGS_PARALLEL_PARTS="2"), stdout=out, stderr=log)
            return proc.returncode, jobs, native
        rc, jobs, native = execute(1)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        self.assertEqual(tgs.digest(native/"tgs.fill.paf"), SERIAL)
        receipt, = jobs.glob("native_units/*/"+tgs.RECEIPT)
        producer = tgs.checked_json(self.root, receipt)
        self.assertEqual(producer["schema_version"], 2)
        self.assertEqual(set(producer["artifacts"]), {"parallel.json", "stdout.paf", "stderr.log", "part-0.log", "part-1.log"})
        self.assertFalse(list(native.glob(".tgs-merge-*")))
        rc, jobs2, native2 = execute(2)
        self.assertEqual(rc, 0, (native2/"map.log").read_text())
        copy = tgs.checked_json(self.root, jobs2/"native_units"/producer["key"]/tgs.RECEIPT)
        self.assertEqual(copy["origin"]["receipt_sha256"], tgs.digest(receipt))
        self.assertEqual(tgs.digest(native2/"tgs.fill.paf"), SERIAL)
        (receipt.parent/"part-1.log").write_text("altered sealed diagnostic")
        rc, _, failed = execute(3)
        self.assertNotEqual(rc, 0)
        self.assertEqual((failed/"tgs.fill.paf").read_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
