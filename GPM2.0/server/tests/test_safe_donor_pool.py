"""SafeDonorPool(chr): chromosome-scoped MUMmer over ONE immutable global D0."""

import hashlib
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from server.tools.lgz_core import repair_mummer as engine
from server.tools.lgz_core.stage_cache import fasta_bytes


def historical_partitions(records):
    """The v1 packing, verbatim, as the byte-identity oracle."""
    large = [[(n, s)] for n, s in records.items() if len(s) >= engine.MUMMER_LARGE_TARGET_BP]
    small = sorted(((n, s) for n, s in records.items() if len(s) < engine.MUMMER_LARGE_TARGET_BP), key=lambda r: -len(r[1]))
    chunks, current, size = [], [], 0
    for record in small:
        if current and size + len(record[1]) > engine.MUMMER_SMALL_CHUNK_BP:
            chunks.append(current)
            current, size = [], 0
        current.append(record)
        size += len(record[1])
    if current:
        chunks.append(current)
    return [*large, *chunks]


class PackingTests(unittest.TestCase):
    def records(self, seed=5, count=300):
        rng = random.Random(seed)
        records, chromosome = {}, {}
        for i in range(count):
            name = f"r{i:04d}"
            records[name] = "A" * rng.choice([150_000, 220_000, 300_000, 480_000, 1_200_000 if i % 37 == 0 else 90_000])
            chromosome[name] = rng.randrange(10)
        return records, chromosome

    def test_default_packing_is_byte_identical_to_v1(self):
        for seed in range(5):
            records, _ = self.records(seed)
            self.assertEqual(engine.partition_mummer_targets(records), historical_partitions(records))

    def test_chr_sorted_packing_halves_scheduled_blocks(self):
        records, chromosome = self.records()
        scope = engine.DonorScope({}, chromosome)
        pools = {c: frozenset(n for n, k in chromosome.items() if k == c) for c in range(10)}
        v1 = engine.partition_mummer_targets(records)
        v2 = engine.partition_mummer_targets(records, order_key=scope.order_key)
        self.assertEqual(sorted(n for p in v1 for n, _ in p), sorted(n for p in v2 for n, _ in p))
        self.assertEqual(sorted(len(p) for p in v1 if len(p) == 1 and len(p[0][1]) >= 1_000_000),
                         sorted(len(p) for p in v2 if len(p) == 1 and len(p[0][1]) >= 1_000_000))
        scheduled = {name: sum(len(engine.scoped_partitions(parts, pool)) for pool in pools.values())
                     for name, parts in (("v1", v1), ("v2", v2))}
        self.assertLessEqual(2 * scheduled["v2"], scheduled["v1"] + len(pools), scheduled)
        global_jobs = len(v1) * len(pools)
        self.assertLess(scheduled["v2"], global_jobs)

    def test_scoped_partitions_and_digest(self):
        parts = [[("a", "A")], [("b", "A"), ("c", "A")], [("d", "A")]]
        self.assertEqual(engine.scoped_partitions(parts, None), [1, 2, 3])
        self.assertEqual(engine.scoped_partitions(parts, frozenset({"c", "d"})), [2, 3])
        self.assertEqual(engine.scoped_partitions(parts, frozenset()), [])
        scope = engine.DonorScope({"chr1": frozenset({"b", "a"})}, {})
        self.assertEqual(scope.digest("chr1"), engine.json_hash(["a", "b"]))
        self.assertEqual(scope.digest("chr9"), engine.json_hash(None))
        self.assertEqual(set(scope.identity()), {"policy", "packing_policy", "donor_pool_digest"})


class ScopedExecutionTests(unittest.TestCase):
    def test_local_indices_map_to_the_shared_global_execution(self):
        calls = []

        class Base:
            partitions = [[("a", "AA")], [("b", "AAAA")], [("c", "A")]]
            inputs = {1: "in-a", 2: "in-b", 3: "in-c"}
            gate = SimpleNamespace(sizes=[2, 4, 1])
            cancel_event = "event"

            def submit_part(self, index, query_bp, fn, *args, **kwargs):
                calls.append((index, args))
                return index

            def partition_size(self, index):
                return self.gate.sizes[index - 1]

        view = engine.ScopedMummerExecution(Base(), [3, 2])
        self.assertEqual(view.partitions, [[("c", "A")], [("b", "AAAA")]])
        self.assertEqual(view.inputs, {1: "in-c", 2: "in-b"})
        self.assertEqual([m["partition"] for m in view.manifest], [1, 2])
        self.assertEqual(view.indices(), [2, 1])  # largest local target first
        self.assertEqual(view.partition_size(1), 1)
        self.assertEqual(view.submit_part(2, 10, len, "server", 2), 2)
        self.assertEqual(calls, [(2, ("server", 2))])
        self.assertEqual(view.cancel_event, "event")

    def test_env_opt_out_validation(self):
        with patch.dict(os.environ, {"GPM_LGZ_DONOR_POOL_SCOPE": "global"}):
            self.assertEqual(engine.donor_scope_mode(), "global")
        with patch.dict(os.environ, {"GPM_LGZ_DONOR_POOL_SCOPE": "everything"}), self.assertRaises(SystemExit):
            engine.donor_scope_mode()

    def test_build_scope_is_absent_without_a_pinned_pool(self):
        self.assertIsNone(engine.build_donor_scope(None, [], ["chr1"]))
        self.assertIsNone(engine.build_donor_scope(SimpleNamespace(scope=None), [], ["chr1"]))

    def test_build_scope_from_locality(self):
        from server.tests.test_reference_locality import build

        locality = build()
        policy = SimpleNamespace(scope="safe_donor_pool_v2", name="donor_locus_policy_v2",
                                 locality=lambda: locality,
                                 assigned_targets=lambda: {("ds", "PS"): frozenset({"chr1A"})})
        members = [{"dataset_name": "ds", "contig_name": q, "fasta_record_name": f"d0_{q}"}
                   for q in ("PS", "c7030", "unplaced", "beaten")]
        members.append({"dataset_name": "late", "contig_name": "x", "fasta_record_name": "d0_late"})
        paths = {"chr3": [{"segment_kind": "source", "dataset_name": "ds", "contig_name": "c7030"},
                          {"segment_kind": "gap", "dataset_name": "", "contig_name": ""}]}
        scope = engine.build_donor_scope(policy, members, ["chr1", "chr1B", "chr3", "not_an_axis"], paths)
        self.assertEqual(scope.pools["chr1"], frozenset({"d0_c7030", "d0_unplaced", "d0_late"}))
        self.assertEqual(scope.pools["chr1B"], frozenset({"d0_PS", "d0_unplaced", "d0_beaten", "d0_late"}))
        self.assertIn("d0_c7030", scope.pools["chr3"])  # q0 path witness
        self.assertNotIn("not_an_axis", scope.pools)  # global D0 for non-axis records
        self.assertLess(scope.order_key("d0_c7030"), scope.order_key("d0_late"))


class CollectionTests(unittest.TestCase):
    """Fake MUMmer: every target record yields one alignment that depends only on that record."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.server = self.root / "gpm_server"
        self.server.mkdir()
        self.events = self.root / "events.jsonl"
        rng = random.Random(9)
        self.records = {f"donor-{i:02d}": "A" * rng.choice([200_000, 350_000, 600_000]) for i in range(40)}
        self.chromosome = {name: i % 4 for i, name in enumerate(self.records)}
        self.members = [{"member_id": n, "dataset_name": "support", "contig_name": n, "fasta_record_name": n}
                        for n in self.records]
        target = self.server / "target.fa"
        target.write_bytes(fasta_bytes(list(self.records.items())))
        self.donor_set = {"donor_set_id": "target", "fasta_relpath": "target.fa",
                          "fasta_sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
        nucmer = self.executable("nucmer", f'''import json, sys
from pathlib import Path
args = sys.argv[1:]
prefix = args[args.index('-p') + 1]
reference, query = args[-2:]
with open({str(self.events)!r}, 'a') as h:
    h.write(json.dumps(Path(reference).read_text().count('>')) + '\\n')
Path(prefix + '.delta').write_text(reference + '\\n' + query + '\\n')
''')
        filter_tool = self.executable("delta-filter", "import sys\nprint(open(sys.argv[-1]).read(), end='')\n")
        coords_tool = self.executable("show-coords", '''import sys
from pathlib import Path
reference, query = Path(sys.argv[-1]).read_text().splitlines()
def records(path):
    out, name = [], None
    for line in Path(path).read_text().splitlines():
        if line.startswith('>'):
            name = line[1:]; out.append([name, 0])
        else:
            out[-1][1] += len(line)
    return out
qname, qlength = records(query)[0]
print(reference + ' ' + query)
print('NUCMER')
for name, length in records(reference):
    k = int(name.split('-')[1])
    start = 1000 + 37 * k
    print(f'{start} {start + 19999} | {start + 11} {start + 20010} | 20000 20000 | 99.{k:02d} | {length} {qlength} | {name} {qname}')
''')
        self.tools = {name: {"resolved": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                             "version": "fixture"}
                      for name, path in (("nucmer", nucmer), ("delta-filter", filter_tool), ("show-coords", coords_tool))}
        for p in (patch.object(engine, "mummer_memory_sample",
                               return_value=engine.job_headroom.Sample(16 << 30, "fixture", None, None, "")),
                  patch.object(engine.os, "sched_getaffinity", return_value=set(range(4)), create=True)):
            p.start()
            self.addCleanup(p.stop)

    def executable(self, name, source):
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\n" + source)
        path.chmod(0o755)
        return path

    def collect(self, label, scope, profile="baseline"):
        dest = self.server / label
        dest.mkdir()
        query = "C" * 30_000 + "N" * 100 + "C" * 30_000
        rows, identities, tasks = engine.collect_mummer(
            self.server, dest, label, "step1", "qsource", ["chr0", "chr1"], {"chr0": query, "chr1": query}, [],
            self.donor_set, self.members, self.tools, 2, loaded_target_records=dict(self.records),
            target_kind="correction", mummer_scope="full", execution_profile=profile, donor_scope=scope)
        return rows, identities, tasks, dest

    @staticmethod
    def portable(rows):
        drop = {"line_number", "partition", "raw_line"}
        return sorted((json.dumps({k: v for k, v in row.items() if k not in drop}, sort_keys=True) for row in rows))

    def scope(self, primary):
        pools = {f"chr{c}": frozenset(n for n, k in self.chromosome.items() if k == c) for c in (0, 1)}
        return engine.DonorScope(pools, primary)

    def test_pool_rows_are_independent_of_packing_and_profile(self):
        sorted_scope = self.scope(self.chromosome)
        scrambled = self.scope({n: random.Random(2).randrange(4) for n in self.records})
        results = {}
        for label, scope, profile in (("sorted", sorted_scope, "baseline"), ("scrambled", scrambled, "baseline"),
                                      ("optimized", sorted_scope, "optimized")):
            rows, _, _, _ = self.collect(label, scope, profile)
            results[label] = rows
            self.assertTrue(rows)
            for row in rows:
                pool = scope.pools[row["chr"]]
                self.assertIn(row["ref_record"], pool)
        self.assertEqual(self.portable(results["sorted"]), self.portable(results["scrambled"]))
        self.assertEqual(self.portable(results["sorted"]), self.portable(results["optimized"]))
        glob, _, _, _ = self.collect("global", None)
        expected = [r for r in glob if r["ref_record"] in sorted_scope.pools[r["chr"]]]
        self.assertEqual(self.portable(results["sorted"]), self.portable(expected))

    def test_scope_schedules_fewer_targets_and_binds_wrapper_fingerprint(self):
        self.collect("global", None)
        global_targets = [json.loads(l) for l in self.events.read_text().splitlines()]
        self.events.unlink()
        _, _, _, dest = self.collect("scoped", self.scope(self.chromosome))
        scoped_targets = [json.loads(l) for l in self.events.read_text().splitlines()]
        self.assertLess(sum(scoped_targets), sum(global_targets))
        wrappers = sorted((dest / "mummer/by_chr").iterdir())
        for wrapper in wrappers:
            payload = json.loads((wrapper / "cache.json").read_text())["fingerprint_payload"]
            self.assertEqual(payload["donor_scope"]["policy"], "safe_donor_pool_v2")
            self.assertEqual(payload["donor_scope"]["packing_policy"], "chr_sorted_small_v1")
            self.assertTrue(payload["donor_scope"]["selected_global_partitions"])
        g = sorted((self.server / "global/mummer/by_chr").iterdir())
        for wrapper in g:
            self.assertNotIn("donor_scope", json.loads((wrapper / "cache.json").read_text())["fingerprint_payload"])

    def test_raw_partition_cache_keys_are_shared_with_global_runs(self):
        records = dict(self.records)
        scope = self.scope({n: 0 for n in records})  # identical packing to v1 (stable sort)
        self.assertEqual(engine.partition_mummer_targets(records, order_key=scope.order_key),
                         engine.partition_mummer_targets(records))
        self.collect("global", None)
        raw = self.server / "grt/cache/step12/raw_mummer/v1"
        before = {p.name for p in raw.iterdir()}
        self.events.unlink()
        self.collect("scoped", scope)
        self.assertFalse(self.events.exists())  # every scheduled raw partition was a cache hit
        self.assertEqual({p.name for p in raw.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
