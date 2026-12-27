"""Focused refill batching/cache safety tests; real PAF equality runs on 180."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest
from unittest.mock import patch

from server.tools.grt_core.common import sha256_file
from server.tools.grt_core.refill_batch import RefillBatchAlignment
from server.tools.grt_core.stage_cache import cached_chromosome_alignment, fasta_bytes, run_minimap


class RefillBatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        target = self.root / "donor.fa"
        target.write_text(">donor\n" + "A" * 1000 + "\n")
        self.donor = {"donor_set_id": "d0-test", "fasta_relpath": "donor.fa",
                      "fasta_sha256": sha256_file(target)}
        self.tool = self.root / "minimap2"
        self.tool.write_text(r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(__file__).parent
with (root / 'calls.log').open('a') as log: log.write(json.dumps(args) + '\n')
if '-d' in args: Path(args[args.index('-d')+1]).write_text('valid-test-index')
queries = []
for line in Path(args[-1]).read_text().splitlines():
 if line.startswith('>'): queries.append(line[1:].split()[0])
rows = []
pairs = [(name,offset,kind) for name in queries for offset,kind in [(0,'P'),(100,'S')]]
if os.environ.get('FAKE_SPLIT_INDEX'):
 pairs = [(name,offset,kind) for offset,kind in [(0,'P'),(100,'S')] for name in queries]
for name,offset,kind in pairs:
  rows.append(f'{name}\t100\t0\t100\t+\tdonor\t1000\t{offset}\t{offset+100}\t100\t100\t60\ttp:A:{kind}\tcg:Z:100M')
Path(args[args.index('-o')+1]).write_text('\n'.join(rows)+'\n')
''')
        self.tool.chmod(0o755)
        self.minimap = {"resolved": str(self.tool), "version": "test", "sha256": sha256_file(self.tool)}
        self.records = [(f"chr{chromosome}__{side}", "A" * 100)
                        for chromosome in (1, 2) for side in ("L", "R")]
        self.query_map = {name: ({"object_id": name.split("__")[0], "chr": name.split("__")[0]}, name[-1])
                          for name, _seq in self.records}

    def provider(self, label, records=None):
        return RefillBatchAlignment(self.root, f"step3_refill_{label}", self.donor,
                                   self.minimap, 2, records or self.records,
                                   self.query_map, {"donor": 1000}, self.root / f"artifact-{label}")

    def emit(self, provider, label, names):
        directory = self.root / label
        directory.mkdir()
        query = directory / "flanks.fa"
        query.write_bytes(fasta_bytes([(name, "A" * 100) for name in names]))
        provider(query, directory / "result.paf", directory)
        return (directory / "result.paf").read_text().splitlines()

    def calls(self):
        path = self.root / "calls.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_one_batch_restores_query_order_and_preserves_secondary_cigar(self):
        batch = self.provider("round1")
        first = self.emit(batch, "chr1", ["chr1__L", "chr1__R"])
        second = self.emit(batch, "chr2", ["chr2__L", "chr2__R"])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual([row.split('\t')[0] for row in first], ["chr1__L"] * 2 + ["chr1__R"] * 2)
        self.assertEqual(len(second), 4)
        self.assertTrue(all("cg:Z:100M" in row for row in first + second))
        self.assertIn("tp:A:S", first[1])
        self.assertIn("-d", self.calls()[0])
        self.assertIn("-P", self.calls()[0])
        self.assertTrue((self.root / "artifact-round1/provenance.json").is_file())
        second_round = self.provider("round2")
        self.emit(second_round, "round2-chr1", ["chr1__L", "chr1__R"])
        self.assertNotIn("-d", self.calls()[1])
        self.assertTrue(self.calls()[1][-2].endswith("target.mmi"))
        self.assertTrue(second_round.provenance["index_cache_hit"])

    def test_multi_part_index_retains_part_then_query_order(self):
        with patch.dict(os.environ, {"FAKE_SPLIT_INDEX": "1"}):
            lines = self.emit(self.provider("multipart"), "multipart-output", ["chr1__L", "chr1__R"])
        self.assertEqual([row.split('\t')[0] for row in lines],
                         ["chr1__L", "chr1__R", "chr1__L", "chr1__R"])
        self.assertEqual(len(self.calls()), 1)

    def test_existing_chromosome_cache_does_not_trigger_a_batch(self):
        parameters = {"preset": "asm5", "cigar": True, "keep_all_chains": True, "threads": 2}
        for number in (1, 2):
            batch = self.provider(f"cache-attempt-{number}")
            path, hit, _key = cached_chromosome_alignment(
                self.root, "step3_refill_stable", "chr1", "q-input", "q-chr", [],
                self.records[:2], {k: v for k, v in self.query_map.items() if k.startswith("chr1")},
                self.donor, True, {"donor": 1000}, self.minimap, parameters, 2,
                cache_scope="step23", alignment_runner=batch)
            self.assertEqual(hit, number == 2)
            self.assertTrue((path / "result.paf").is_file())
            if hit:
                self.assertIsNone(batch.cache_dir)
        self.assertEqual(len(self.calls()), 1)

    def run_round(self, label, records, *, round_name="round1", members=None, reuse_sources=True, raw_round1=None):
        from server.tools.lgz_core.step2_engine import run_refill_alignment
        return run_refill_alignment(
            self.root, self.root / label, label, "same-q1", list(records), records, [], self.donor,
            [{"fasta_record_name": "donor"}] if members is None else members,
            self.minimap, 2, round_name=round_name, raw_round1=raw_round1,
            loaded_donor_records={"donor": "A" * 1000} if reuse_sources else None,
        )

    def test_round2_rebinds_only_identical_ordered_flanks(self):
        seq = 'A'*100 + 'N'*100 + 'C'*100
        raw = {}
        first = {'same': seq, 'changed': seq}
        second = {'same': seq, 'changed': seq[:-1] + 'G'}
        with patch.dict(os.environ, {'FAKE_SPLIT_INDEX': '1'}):
            _, _, before, _ = self.run_round('first', first, raw_round1=raw)
            _, _, after, _ = self.run_round('second', second, round_name='round2', raw_round1=raw)
        mapped = self.root/'second/refill/round2/batch/flanks.fa'
        self.assertEqual(mapped.read_bytes(), (self.root/after['changed']['query_relpath']).read_bytes())
        a = self.root/before['same']['raw_relpath']
        b = self.root/after['same']['raw_relpath']
        provenance = json.loads((b.parent/'batch_provenance.json').read_bytes())
        self.assertEqual(provenance['source_sha256'], sha256_file(a))
        self.assertNotEqual(a.read_bytes(), b.read_bytes())
        expected = [provenance['query_names'][name] + '\t' + rest
                    for name, rest in (line.split('\t', 1) for line in a.read_text().splitlines())]
        self.assertEqual(b.read_text().splitlines(), expected)

    def test_step2_partial_resume_maps_only_missing_queries_and_uses_new_budget(self):
        seq = "A" * 100 + "N" * 100 + "C" * 100
        records = {"chr2": seq, "terminal": "N" * 100 + "C", "chr1": seq, "ungapped": "AC"}
        with patch.dict(os.environ, {"FAKE_SPLIT_INDEX": "1", "GPM_RUN_THREADS": "1"}):
            self.run_round("seed", {"chr1": seq})
        with patch.dict(os.environ, {"FAKE_SPLIT_INDEX": "1", "GPM_RUN_THREADS": "4"}):
            gaps, _, artifacts, _ = self.run_round("partial", records)
        self.assertEqual(len(self.calls()), 2)
        cmd = self.calls()[1]
        available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        self.assertEqual(int(cmd[cmd.index("-t") + 1]), min(4, available))
        self.assertIn("-P", cmd)
        self.assertNotIn("-d", cmd)
        self.assertEqual(list(artifacts), ["chr2", "chr1"])
        self.assertIn("missing_terminal_flank", [g["invalid_flank_reason"] for g in gaps])
        partial = self.root / "partial/refill/round1"
        raw = partial / "batch"
        self.assertEqual(json.loads((raw / "provenance.json").read_bytes())["query_count"], 2)
        self.assertEqual((raw / "flanks.fa").read_bytes(), (self.root / artifacts["chr2"]["query_relpath"]).read_bytes())
        for chrom in artifacts:
            paf = self.root / artifacts[chrom]["raw_relpath"]
            sides = [line.split(b"\t")[0][-1:] for line in paf.read_bytes().splitlines()]
            self.assertEqual(sides, [b"L", b"R", b"L", b"R"])
        merged = (partial / "result.paf").read_bytes()
        self.assertEqual(merged, b"".join((self.root / a["raw_relpath"]).read_bytes() for a in artifacts.values()))
        self.run_round("all-hit", records)
        self.assertEqual(len(self.calls()), 2)
        self.assertFalse((self.root / "all-hit/refill/round1/batch").exists())
        self.assertEqual(merged, (self.root / "all-hit/refill/round1/result.paf").read_bytes())

    def test_step2_recreates_missing_leaf_from_complete_raw_batch_without_mapping(self):
        seq = "A" * 100 + "N" * 100 + "C" * 100
        records = {chrom: seq for chrom in ("chr2", "chr1", "chr3")}
        with patch.dict(os.environ, {"FAKE_SPLIT_INDEX": "1"}):
            _, _, cold, _ = self.run_round("cold", records)
        key = Path(cold["chr1"]["raw_relpath"]).parent.name
        shutil.rmtree(self.root / "grt/cache/step12/step2_refill_round1" / key)
        _, _, restored, _ = self.run_round("restored", records)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(json.loads((self.root / "restored/refill/round1/batch/provenance.json").read_bytes())["query_count"], 6)
        self.assertEqual((self.root / cold["chr1"]["raw_relpath"]).read_bytes(), (self.root / restored["chr1"]["raw_relpath"]).read_bytes())
        self.assertEqual((self.root / "cold/refill/round1/result.paf").read_bytes(), (self.root / "restored/refill/round1/result.paf").read_bytes())

    def test_step2_empty_round_skips_io_but_not_terminal_reason_or_independent_round2(self):
        seq = "A" * 100 + "N" * 100 + "C" * 100
        with patch("server.tools.lgz_core.step2_engine.read_fasta_allow_empty", side_effect=AssertionError("D0 parsed")):
            for label, record, members, reason in [("terminal", "N" * 100 + "A", None, "no_valid_flank_queries"),
                                                   ("no-gap", "ACGT", None, "no_valid_flank_queries"),
                                                   ("no-donor", seq, [], "empty_donor_set")]:
                gaps, candidates, artifacts, rejections = self.run_round(label, {"chr1": record}, members=members, reuse_sources=False)
                self.assertEqual((candidates, artifacts, rejections), ([], {}, []))
                if label == "terminal":
                    self.assertEqual(gaps[0]["invalid_flank_reason"], "missing_terminal_flank")
                folder = self.root / label / "refill/round1"
                self.assertEqual([p.name for p in folder.iterdir()], ["status.json"])
                self.assertEqual(json.loads((folder / "status.json").read_text())["reason"], reason)
        self.assertFalse((self.root / "grt/cache").exists())
        self.assertEqual(self.calls(), [])
        self.run_round("terminal", {"chr1": seq}, round_name="round2")
        self.assertEqual(len(self.calls()), 1)

    def test_baseline_refill_requests_same_all_chain_policy_as_batch(self):
        query_dir = self.root / "baseline"
        query_dir.mkdir()
        query = query_dir / "query.fa"
        query.write_bytes(fasta_bytes(self.records))
        run_minimap(str(self.tool), 2, self.root / "donor.fa", query,
                    query_dir / "result.paf", query_dir, keep_all_chains=True)
        self.assertIn("-P", self.calls()[0])
        self.emit(self.provider("equivalent"), "equivalent-output", [name for name, _sequence in self.records])
        self.assertIn("-P", self.calls()[1])
        self.assertEqual((query_dir / "result.paf").read_bytes(), (self.root / "equivalent-output/result.paf").read_bytes())

    def test_corrupt_index_is_rebuilt_for_a_new_batch(self):
        self.emit(self.provider("first"), "first-output", ["chr1__L"])
        index = next((self.root / "grt/cache/minimap_index/v1").glob("*/target.mmi"))
        index.write_text("corrupted")
        self.emit(self.provider("second"), "second-output", ["chr1__L"])
        self.assertIn("-d", self.calls()[1])
        self.assertEqual(index.read_text(), "valid-test-index")

    def test_failure_cannot_publish_success_and_retry_releases_locks(self):
        with patch("server.tools.grt_core.refill_batch.subprocess.run", side_effect=subprocess.CalledProcessError(1, "minimap2")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.emit(self.provider("failed"), "failed-output", ["chr1__L"])
        self.assertFalse(list((self.root / "grt/cache").rglob("cache.json")))
        self.assertTrue(list((self.root / "grt/failed").iterdir()))
        self.emit(self.provider("retry"), "retry-output", ["chr1__L"])
        self.assertEqual(len(self.calls()), 1)

    def test_duplicate_ids_fail_before_mapping(self):
        with self.assertRaises(SystemExit):
            self.emit(self.provider("duplicate", self.records + self.records[:1]), "duplicate-output", ["chr1__L"])
        self.assertEqual(self.calls(), [])


@unittest.skipUnless(shutil.which("minimap2"), "real minimap2 is not installed")
class RealRefillContextTests(unittest.TestCase):
    def test_real_partial_refill_matches_cold_batch_paf_candidates_and_rejections(self):
        from server.tests.test_q0_admission import dna
        from server.tools.lgz_core.step2_engine import run_refill_alignment
        exe = shutil.which("minimap2")
        tool = {"resolved": exe, "version": subprocess.check_output([exe, "--version"], text=True).strip()}
        records, donors = {}, {}
        for n, chrom in enumerate(("chrB", "chrA")):
            left, right = dna(3000, 501+n), dna(3000, 601+n)
            records[chrom] = left + "N" * 100 + right
            # Two genuine competing donor contexts per chromosome.
            for k in (1, 2):
                donors[f"donor{n}_{k}"] = left + dna(400, 700+10*n+k) + right
        members = [dict(fasta_record_name=k, member_id=k, dataset_name="ds", contig_name=k,
                        source_start="1", source_end=str(len(seq)), orientation="+") for k, seq in donors.items()]
        with tempfile.TemporaryDirectory() as tmp:
            def run(workspace, label, query):
                root = Path(tmp) / workspace
                root.mkdir(exist_ok=True)
                target = root / "d0.fa"
                target.write_bytes(fasta_bytes(donors.items()))
                donor = {"donor_set_id": "D0", "fasta_relpath": target.name, "fasta_sha256": sha256_file(target)}
                _, candidates, _, rejections = run_refill_alignment(
                    root, root / label, label, "q1", list(query), query, [], donor, members, tool, 2,
                    loaded_donor_records=donors)
                directory = root / label / "refill/round1"
                count = json.loads((directory / "batch/provenance.json").read_bytes())["query_count"]
                return count, (directory / "result.paf").read_bytes(), candidates, list(rejections)
            cold = run("all", "cold", records)
            run("partial", "seed", {"chrA": records["chrA"]})
            partial = run("partial", "resumed", records)
            self.assertEqual((cold[0], partial[0]), (4, 2))
            self.assertEqual(partial[1:], cold[1:])
            self.assertEqual({r["source_contig"] for r in cold[2]}, set(donors))
            self.assertTrue(any(r["reason"] == "anchors_on_different_donor_members" for r in cold[3]))

    def test_all_chains_retain_more_than_five_competing_full_source_contexts(self):
        from server.tests.test_q0_admission import dna
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            left, right = dna(2000, 813), dna(2000, 814)
            records = [("left", left), ("right", right)]
            donors = [(f"donor{n}", left + dna(500, n + 50) + right) for n in range(8)]
            target = root / "donor.fa"
            target.write_bytes(fasta_bytes(donors))
            donor = {"donor_set_id": "D0", "fasta_relpath": "donor.fa", "fasta_sha256": sha256_file(target)}
            executable = shutil.which("minimap2")
            minimap = {"resolved": executable, "version": subprocess.check_output([executable, "--version"], text=True).strip()}
            query_map = {name: ({"object_id": "gap", "chr": "chr1"}, side) for name, side in (("left", "L"), ("right", "R"))}
            query = root / "queries.fa"
            query.write_bytes(fasta_bytes(records))
            run_minimap(executable, 1, target, query, root / "baseline.paf", root, keep_all_chains=True)
            batch = RefillBatchAlignment(root, "step3_refill_round1", donor, minimap, 1, records,
                                         query_map, {name: len(seq) for name, seq in donors}, root / "artifact")
            output = root / "output"
            output.mkdir()
            batch(query, output / "result.paf", output)
            baseline = (root / "baseline.paf").read_text().splitlines()
            batched = (output / "result.paf").read_text().splitlines()
            self.assertEqual(sorted(baseline), sorted(batched))
            for query_name in ("left", "right"):
                self.assertEqual({line.split("\t")[5] for line in baseline if line.split("\t")[0] == query_name},
                                 {name for name, _sequence in donors})


if __name__ == "__main__":
    unittest.main()
