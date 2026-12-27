"""Unified ReferenceLocality kernel: geometry classes, projections, receipts and authorization."""

import json
import random
import tempfile
import time
import unittest
from pathlib import Path

from server.tests.locality_fixture import AXES, paf, write_paf
from server.tools.lgz_core import reference_locality as rl
from server.tools.lgz_core.q0_backbone_prepare import place_contig

M = 1_000_000

# name -> (length, PAF lines)
CASES = {
    "PS": (M, [paf("PS", M, 0, M, "+", "chr1A", 0, M),
               paf("PS", M, 0, M, "+", "chr1B", 0, M, mq=0, tp="S", de=0.02)]),
    "c5050": (2 * M, [paf("c5050", 2 * M, 0, M, "+", "chr1", 0, M),
                      paf("c5050", 2 * M, M, 2 * M, "+", "chr2", 5 * M, 6 * M)]),
    "c7030": (2 * M, [paf("c7030", 2 * M, 0, 1_400_000, "+", "chr1", 0, 1_400_000),
                      paf("c7030", 2 * M, 1_400_000, 2 * M, "+", "chr2", 5 * M, 5_600_000)]),
    "c955hi": (2 * M, [paf("c955hi", 2 * M, 0, 1_900_000, "+", "chr1", 0, 1_900_000),
                       paf("c955hi", 2 * M, 1_900_000, 2 * M, "+", "chr2", 5 * M, 5_100_000)]),
    "c955lo": (400_000, [paf("c955lo", 400_000, 0, 380_000, "+", "chr1", 0, 380_000),
                         paf("c955lo", 400_000, 380_000, 400_000, "+", "chr2", 5 * M, 5_020_000)]),
    "inv": (M, [paf("inv", M, 0, 400_000, "+", "chr1", M, 1_400_000),
                paf("inv", M, 400_000, 500_000, "-", "chr1", 1_400_000, 1_500_000, tp="I"),
                paf("inv", M, 500_000, M, "+", "chr1", 1_500_000, 2 * M)]),
    "flip": (M, [paf("flip", M, 0, 400_000, "+", "chr1", M, 1_400_000),
                 paf("flip", M, 400_000, 500_000, "-", "chr1", 1_400_000, 1_500_000),
                 paf("flip", M, 500_000, M, "+", "chr1", 1_500_000, 2 * M)]),
    "jump": (M, [paf("jump", M, 0, 500_000, "+", "chr1", 0, 500_000),
                 paf("jump", M, 500_000, M, "+", "chr1", 10 * M, 10 * M + 500_000)]),
    "smalljump": (M, [paf("smalljump", M, 0, 500_000, "+", "chr1", 0, 500_000),
                      paf("smalljump", M, 500_000, M, "+", "chr1", 1_100_000, 1_600_000)]),
    "partial": (M, [paf("partial", M, 0, 300_000, "+", "chr1", 0, 300_000)]),
    "unplaced": (M, [paf("unplaced", M, 0, 50_000, "+", "chr1", 0, 50_000)]),
    "repeat": (M, [paf("repeat", M, 0, M, "+", "chr1", 0, M, mq=0),
                   paf("repeat", M, 0, M, "+", "chr2", 0, M, mq=0)]),
    "window": (M, [paf("window", M, 0, M, "+", "chr1", 0, M, mq=255, window=True)]),
    "winminor": (M, [paf("winminor", M, 0, 900_000, "+", "chr1", 0, 900_000),
                     paf("winminor", M, 900_000, M, "+", "chr2", 0, 100_000, mq=255, window=True)]),
    "winextend": (M, [paf("winextend", M, 0, 600_000, "+", "chr1", 0, 600_000),
                      paf("winextend", M, 600_000, M, "+", "chr1", 600_000, M, mq=255, window=True)]),
    "tie": (M, [paf("tie", M, 0, M, "+", "chr1A", 0, M, de=0.001),
                paf("tie", M, 0, M, "+", "chr1B", 0, M, de=0.005)]),
    "beaten": (M, [paf("beaten", M, 0, M, "+", "chr1A", 0, M, de=0.001),
                   paf("beaten", M, 0, M, "+", "chr1B", 0, M, de=0.03)]),
    "shadow": (M, [paf("shadow", M, 0, M, "+", "chr1A", 0, M, de=0.001),
                   paf("shadow", M, 0, M, "+", "chr1B", 0, M, mq=0, de=0.001)]),
    "unaligned": (M, []),
}


def build(cases=CASES, multipart=False, shuffle=None, cuts=None):
    with tempfile.TemporaryDirectory() as d:
        lines = [line for _, rows in cases.values() for line in rows]
        if shuffle is not None:
            random.Random(shuffle).shuffle(lines)
        path = write_paf(Path(d) / "x.paf", lines)
        scope = rl._scope("test", "asm10", 50, 2 if multipart else 1, None)
        return rl.build_reference_locality({"ds": path}, {("ds", q): n for q, (n, _) in cases.items()}, AXES,
                                           scopes={"ds": scope}, cuts=cuts)


class GeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.single = build()
        cls.multi = build(multipart=True)

    def cls_of(self, name, locality=None):
        return (locality or self.single).profiles["ds", name]["cls"]

    def arms(self, name, locality=None):
        return [(a["target"], a["q_lo"], a["q_hi"], a["role"]) for a in (locality or self.single).profiles["ds", name]["arms"]]

    def group(self, name, locality=None, coverage=60):
        c = (locality or self.single).profiles["ds", name]
        return sorted(rl.group_targets(c["summary"], c["length"], coverage))

    def test_homoeolog_primary_plus_secondary(self):
        self.assertEqual(self.cls_of("PS"), "unique_single_arm")
        self.assertEqual(self.arms("PS"), [("chr1A", 0, M, "primary")])
        self.assertEqual(self.group("PS"), ["chr1A"])  # secondary-only bloat suppressed
        self.assertIn(("ds", "PS"), self.single.safe_donor_pool("chr1B"))  # still a conservative pool member

    def test_50_50_chimera_routes_to_unplaced(self):
        c = self.single.profiles["ds", "c5050"]
        self.assertEqual(c["cls"], "split_arm_inter_chr")
        self.assertEqual(c["junctions"], [[M, M]])
        self.assertEqual(c["mount"], [])
        self.assertEqual(self.group("c5050"), [])
        self.assertEqual(self.group("c5050", coverage=10), [])  # never a dual-partition chimera

    def test_70_30_chimera_routes_to_majority_only(self):
        self.assertEqual(self.cls_of("c7030"), "split_arm_inter_chr")
        self.assertEqual(self.group("c7030"), ["chr1"])
        self.assertEqual(self.group("c7030", coverage=10), ["chr1"])
        self.assertEqual(self.single.profiles["ds", "c7030"]["mount"], ["chr1"])

    def test_95_5_above_and_below_minor_floor(self):
        self.assertEqual(self.cls_of("c955hi"), "split_arm_inter_chr")
        self.assertEqual([a[0] for a in self.arms("c955hi")], ["chr1", "chr2"])
        self.assertEqual(self.cls_of("c955lo"), "unique_single_arm")
        others = self.single.profiles["ds", "c955lo"]["others"]
        self.assertEqual([(o["target"], o["status"]) for o in others], [("chr2", "sub_floor")])
        self.assertIn(("ds", "c955lo"), self.single.safe_donor_pool("chr2"))

    def test_tagged_inversion_stays_in_arm_untagged_flip_splits(self):
        self.assertEqual(self.cls_of("inv"), "unique_single_arm")
        self.assertEqual(self.single.profiles["ds", "inv"]["junctions"], [])
        self.assertEqual(self.cls_of("flip"), "split_arm_intra_chr")
        self.assertEqual(self.single.profiles["ds", "flip"]["junctions"], [[400_000, 400_000], [500_000, 500_000]])

    def test_intra_chromosome_jump_threshold(self):
        self.assertEqual(self.cls_of("jump"), "split_arm_intra_chr")
        self.assertEqual(self.single.profiles["ds", "jump"]["junctions"], [[500_000, 500_000]])
        self.assertEqual(self.cls_of("smalljump"), "unique_single_arm")  # 600 kb < max(1 Mb, 2*qgap)

    def test_reference_absent_partial_and_unplaced(self):
        self.assertEqual(self.cls_of("partial"), "ref_absent_partial")
        self.assertEqual(self.group("partial"), [])
        self.assertEqual(self.group("partial", coverage=25), ["chr1"])
        self.assertEqual(self.cls_of("unplaced"), "ref_absent_unplaced")
        for chrom in ("chr1", "chr2", "chr3"):
            self.assertIn(("ds", "unplaced"), self.single.safe_donor_pool(chrom))  # broadcast

    def test_mapq0_repeat_abstains(self):
        self.assertEqual(self.cls_of("repeat"), "short_or_repeat_abstain")
        self.assertEqual(self.group("repeat"), [])
        self.assertIn(("ds", "repeat"), self.single.safe_donor_pool("chr2"))

    def test_window_255_primary_versus_window_only_minor(self):
        self.assertEqual(self.cls_of("window"), "unique_single_arm")
        self.assertEqual(self.arms("window"), [("chr1", 0, M, "primary")])
        self.assertEqual(self.cls_of("winminor"), "unique_single_arm")
        self.assertEqual([a[0] for a in self.arms("winminor")], ["chr1"])  # never minted a chr2 arm
        self.assertEqual(self.arms("winextend"), [("chr1", 0, M, "primary")])  # window rows extend natives

    def test_two_part_index_competition_and_abstention(self):
        for locality in (self.single, self.multi):
            self.assertEqual(self.cls_of("beaten", locality), "unique_single_arm")
            self.assertEqual(self.group("beaten", locality), ["chr1A"])
            beaten = locality.profiles["ds", "beaten"]["others"]
            self.assertEqual([(o["target"], o["status"]) for o in beaten], [("chr1B", "beaten")])
            self.assertEqual(self.cls_of("tie", locality), "co_mapping_homoeolog")
            self.assertEqual(self.group("tie", locality), ["chr1A", "chr1B"])  # genuine tie retained
        # Single-part MAPQ is meaningful; a multi-part index treats a comparable
        # MAPQ-0 row on another part as a cross-part repeat and abstains.
        self.assertEqual(self.cls_of("shadow", self.single), "unique_single_arm")
        self.assertEqual(self.cls_of("shadow", self.multi), "short_or_repeat_abstain")

    def test_unaligned(self):
        self.assertEqual(self.cls_of("unaligned"), "unaligned")
        self.assertIn(("ds", "unaligned"), self.single.safe_donor_pool("chr3"))

    def test_deterministic_canonical_snapshot(self):
        shuffled = build(shuffle=7)
        self.assertEqual(shuffled.payload, self.single.payload)
        self.assertEqual(rl.ReferenceLocality.from_bytes(self.single.payload).digest, self.single.digest)
        with self.assertRaises(rl.LocalityError):
            rl.ReferenceLocality.from_bytes(self.single.payload.replace(b"\n", b" \n"))
        doc = json.loads(self.single.payload)
        doc["kernel"] = "other"
        with self.assertRaises(rl.LocalityError):
            rl.ReferenceLocality(doc)

    def test_length_mismatch_is_corruption(self):
        with tempfile.TemporaryDirectory() as d:
            path = write_paf(Path(d) / "x.paf", [paf("q", 999, 0, 999, "+", "chr1", 0, 999)])
            with self.assertRaises(rl.LocalityError):
                rl.build_reference_locality({"ds": path}, {("ds", "q"): 1000}, AXES)

    def test_nested_projections_mount_group_pool(self):
        for locality in (self.single, self.multi):
            mount = locality.mount_projection()
            for coverage in (0, 25, 60, 90):
                group = locality.group_projection(coverage)
                assigned = {key: frozenset(chrs) for chrom, keys in group.items() for key in keys
                            for chrs in [[c for c, ks in group.items() if key in ks]]}
                for chrom in AXES:
                    m, g = mount.get(chrom, frozenset()), group.get(chrom, frozenset())
                    pool = locality.safe_donor_pool(chrom, assigned=assigned)
                    self.assertLessEqual(m, g, (coverage, chrom))
                    self.assertLessEqual(g, pool, (coverage, chrom))

    def test_pool_preserves_every_v1_policy_path(self):
        # A source without frozen rows may be promoted under v1: broadcast it;
        # v2 only broadcasts non-localized sources.
        assigned = {("ds", "c5050"): frozenset(), ("ds", "PS"): frozenset({"chr1A", "chr1B"})}
        v1 = self.single.safe_donor_pool("chr3", assigned=assigned, donor_policy="donor_assignment_policy_v1")
        v2 = self.single.safe_donor_pool("chr3", assigned=assigned, donor_policy="donor_locus_policy_v2")
        self.assertIn(("ds", "c5050"), v1)
        self.assertNotIn(("ds", "c5050"), v2)
        self.assertIn(("ds", "PS"), self.single.safe_donor_pool("chr1B", assigned=assigned))
        self.assertIn(("other", "x"), self.single.safe_donor_pool("chr3", assigned={("other", "x"): frozenset()}))


class MountParityTests(unittest.TestCase):
    def test_mount_is_exactly_place_contig(self):
        rng = random.Random(11)
        for trial in range(200):
            n = rng.randrange(10_000, 400_000)
            hits = []
            for _ in range(rng.randrange(1, 6)):
                a = rng.randrange(0, n - 1000)
                b = rng.randrange(a + 500, min(n, a + 300_000) + 1)
                hits.append((a, b, rng.choice("+-"), rng.choice(["chr1", "chr2", "chr3"]),
                             rng.randrange(0, 10 * M), 0, rng.choice([0, 5, 10, 60, 255]), rng.random() < 0.2))
            rows = [(qs, qe, st, t, ts, ts + (qe - qs), mq, win, False, qe - qs, 999_000)
                    for qs, qe, st, t, ts, _, mq, win in hits]
            expected = place_contig([(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]) for r in rows], n)
            self.assertEqual(rl.mount_targets(rows, n), [expected[0]] if expected else [], trial)

    def test_mount_respects_certified_cuts(self):
        rows = [(0, 600_000, "+", "chr1", 0, 600_000, 60, False, False, 600_000, 999_000),
                (600_000, M, "+", "chr2", 0, 400_000, 60, False, False, 400_000, 999_000)]
        self.assertEqual(rl.mount_targets(rows, M), ["chr1"])
        self.assertEqual(rl.mount_targets(rows, M, [(600_000, 600_000)]), ["chr1", "chr2"])


class AuthorizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loc = build()

    def auth(self, name, lo, hi, target, role="addition"):
        return self.loc.authorize_donor_interval("ds", name, lo, hi, target, role)

    def test_clean_arm_allowed_and_junction_crossing(self):
        self.assertEqual(self.auth("c7030", 100_000, 200_000, "chr1").reason, "arm_local_target")
        self.assertEqual(self.auth("c7030", 1_300_000, 1_400_000, "chr1").status, "allowed")  # touching
        self.assertEqual(self.auth("c7030", 1_300_000, 1_400_001, "chr1").reason, "donor_crosses_suspected_junction")
        self.assertEqual(self.auth("c7030", 1_399_999, 1_500_000, "chr2").reason, "donor_crosses_suspected_junction")
        self.assertEqual(self.auth("c7030", 1_400_000, 1_500_000, "chr2", "addition").reason,
                         "minority_arm_without_two_flanks")
        self.assertEqual(self.auth("c7030", 1_400_000, 1_500_000, "chr2", "terminal_addition").reason,
                         "ambiguous_assignment_single_terminal_anchor")

    def test_foreign_exclusive_arm_rejected_for_every_role(self):
        for role in ("guide", "addition", "terminal_addition"):
            self.assertEqual(self.auth("PS", 10_000, 50_000, "chr1B", role).reason, "donor_in_foreign_arm")
            self.assertEqual(self.auth("c7030", 10_000, 50_000, "chr3", role).reason, "donor_in_foreign_arm")

    def test_window_junction_one_base_overlap(self):
        cases = {"gapped": (M, [paf("gapped", M, 0, 400_000, "+", "chr1", 0, 400_000),
                                paf("gapped", M, 450_000, M, "+", "chr2", 0, 550_000)])}
        loc = build(cases)
        self.assertEqual(loc.profiles["ds", "gapped"]["junctions"], [[400_000, 450_000]])
        auth = loc.authorize_donor_interval
        self.assertEqual(auth("ds", "gapped", 450_000, 550_000, "chr2", "addition").status, "allowed")  # touching
        self.assertEqual(auth("ds", "gapped", 449_999, 550_000, "chr2", "guide").status, "rejected")
        self.assertEqual(auth("ds", "gapped", 300_000, 400_000, "chr1", "addition").status, "needs_proof")  # minor arm
        self.assertEqual(auth("ds", "gapped", 300_000, 400_001, "chr1", "addition").status, "rejected")

    def test_co_mapping_and_unlocalized_fallbacks(self):
        self.assertEqual(self.auth("tie", 0, 100_000, "chr1A").status, "needs_proof")
        self.assertEqual(self.auth("tie", 0, 100_000, "chr1D").status, "fallback")
        self.assertEqual(self.auth("partial", 100_000, 200_000, "chr1").status, "allowed")
        self.assertEqual(self.auth("partial", 600_000, 700_000, "chr1").reason, "unlocalized_interval")
        self.assertEqual(self.auth("repeat", 0, 10_000, "chr1").reason, "repeat_abstained")
        self.assertEqual(self.auth("unaligned", 0, 10, "chr1").reason, "reference_absent")
        self.assertFalse(self.auth("unaligned", 0, 10, "chr1").localized)
        with self.assertRaises(rl.LocalityError):
            self.auth("PS", 0, M + 1, "chr1A")

    def test_edge_slack_and_contig_gate(self):
        cases = {"edge": (M, [paf("edge", M, 15_000, M - 15_000, "+", "chr1", 0, M - 30_000)])}
        loc = build(cases)
        self.assertEqual(loc.authorize_donor_interval("ds", "edge", 0, 5_000, "chr1", "terminal_addition").status, "allowed")
        self.assertEqual(loc.contig_gate("ds", "edge", "chr1").status, "allowed")
        self.assertEqual(loc.contig_gate("ds", "edge", "chr2").reason, "donor_in_foreign_arm")
        self.assertEqual(self.loc.contig_gate("ds", "c7030", "chr1").status, "defer")
        self.assertEqual(self.loc.contig_gate("ds", "partial", "chr1").status, "defer")
        self.assertEqual(self.loc.contig_gate("ds", "unplaced", "chr1").status, "fallback")

    def test_50_50_chimera_is_symmetric_across_both_arms(self):
        # Exact 50/50 chimera must NOT grant a proof-free pass to the
        # lexicographically first chromosome (chr1 vs chr2 symmetric).
        for chrom, lo, hi in (("chr1", 100_000, 200_000), ("chr2", 1_100_000, 1_200_000)):
            for role in ("addition", "guide"):
                d = self.auth("c5050", lo, hi, chrom, role)
                self.assertEqual((d.status, d.reason), ("needs_proof", "minority_arm_without_two_flanks"), (chrom, role))
            dt = self.auth("c5050", lo, hi, chrom, "terminal_addition")
            self.assertEqual((dt.status, dt.reason), ("rejected", "ambiguous_assignment_single_terminal_anchor"), chrom)
        self.assertEqual(self.auth("c5050", 100_000, 200_000, "chr3", "guide").reason, "donor_in_foreign_arm")
        self.assertEqual(self.auth("c5050", 1_100_000, 1_200_000, "chr3", "guide").reason, "donor_in_foreign_arm")

    def test_relied_interval_uses_used_and_extract_hull(self):
        self.assertEqual(rl.relied_interval({"source_start": 10, "source_end": 20}), (9, 20))
        self.assertEqual(rl.relied_interval({"used_source_start": 10, "used_source_end": 20,
                                             "source_start": 1, "source_end": 99}), (9, 20))
        self.assertEqual(rl.relied_interval({"used_source_start": 10, "used_source_end": 20,
                                             "extract_source_start": 5, "extract_source_end": 30}), (4, 30))
        self.assertIsNone(rl.relied_interval({"chr": "chr1"}))


class ReceiptTests(unittest.TestCase):
    def run_dir(self, root, command, receipt=None, stderr=None):
        run = root / "runs" / "ds_vs_ref"
        run.mkdir(parents=True)
        (root / "data/reference").mkdir(parents=True)
        ref = root / "data/reference/ref.fa"
        ref.write_text(">chr1\nACGT\n")
        (run / "command.sh").write_text(command)
        if receipt is not None:
            (run / "result.alignment.json").write_text(json.dumps(receipt))
        if stderr is not None:
            (run / "attempt").mkdir()
            (run / "attempt/native.stderr").write_text(stderr)
        return run, ref

    WRAPPER = ("#!/usr/bin/env bash\nset -euo pipefail\ncd {run}\n"
               "exec python3 /w/.lib/tools/long_cigar_recovery/server_alignment.py --server-dir /w --run-dir {run} "
               "--target {ref} --query /w/ds.fa --threads \"${{GPM_TASK_THREADS:-8}}\" --preset asm10 --result result.paf "
               "> stdout.log 2> stderr.log\n")

    def receipt(self, **extra):
        return {"schema": 1, "status": "complete", "scope": "initial_reference_asm10", "output_sha256": "abc",
                "requested_options": {"minimap_batch": "1G"},
                "native_sources": [{"queries": [], "paf_sha256": "x", "options": {"preset": "asm10", "query_batch": "1G",
                                                                                   "minimizer_filter_argument": None,
                                                                                   "threads": "8"}}], **extra}

    def scope(self, command, receipt=None, stderr=None, bases=1000, paf_sha256="abc"):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = root / "runs" / "ds_vs_ref"
            ref = root / "data/reference/ref.fa"
            run_dir, ref = self.run_dir(root, command.format(run=run, ref=ref), receipt, stderr)
            return rl.receipt_scope(run_dir, ref, bases, paf_sha256=paf_sha256)

    def test_wrapper_single_part_has_preset_secondary_limit(self):
        scope = self.scope(self.WRAPPER, self.receipt())
        self.assertEqual((scope["kind"], scope["best_n"], scope["index_part_count"], scope["secondary_limit"]),
                         ("server_alignment", 50, 1, 50))
        self.assertEqual(scope["query_batch"], "1G")  # -K is a query minibatch, not index splitting

    def test_wrapper_multipart_has_no_global_mapq(self):
        for kwargs in ({"stderr": "[M::main::1.0] loaded/built the index for 11 target sequence(s)\n"
                                  "[M::main::9.0] loaded/built the index for 10 target sequence(s)\n"},
                       {"bases": 14_500_000_000},
                       {"receipt_extra": {"index_part_count": 2}}):
            receipt = self.receipt(**kwargs.pop("receipt_extra", {}))
            scope = self.scope(self.WRAPPER, receipt, **kwargs)
            self.assertEqual((scope["multipart"], scope["secondary_limit"]), (True, 0), kwargs)
        parts = self.receipt(native_sources=[{"part_index": 0, "options": {"preset": "asm10"}},
                                             {"part_index": 1, "options": {"preset": "asm10"}}])
        self.assertEqual(self.scope(self.WRAPPER, parts)["index_part_count"], 2)

    def test_wrapper_receipt_must_be_complete_and_bound(self):
        missing = self.scope(self.WRAPPER, None)
        self.assertEqual((missing["multipart"], missing["secondary_limit"]), (True, 0))
        running = self.scope(self.WRAPPER, self.receipt(status="running"))
        self.assertEqual((running["multipart"], running["secondary_limit"]), (True, 0))
        mismatch = self.scope(self.WRAPPER, self.receipt(), paf_sha256="other")
        self.assertEqual((mismatch["reason"], mismatch["multipart"], mismatch["secondary_limit"]),
                         ("receipt_output_mismatch", True, 0))
        other = self.WRAPPER.replace("--target {ref}", "--target /elsewhere.fa")
        other_scope = self.scope(other, self.receipt())
        self.assertEqual((other_scope["multipart"], other_scope["secondary_limit"]), (True, 0))

    def test_missing_receipt_on_wheat_fails_closed_and_blocks_shadowed_contig(self):
        # 14.5 Gb wheat with missing result.alignment.json must fail closed
        # (multipart=True, index_part_count >= 2) and abstain on chr1A/chr1B shadow.
        scope = self.scope(self.WRAPPER, None, bases=14_500_000_000)
        self.assertTrue(scope["multipart"])
        self.assertGreaterEqual(scope["index_part_count"], 2)
        self.assertEqual(scope["secondary_limit"], 0)
        with tempfile.TemporaryDirectory() as d:
            path = write_paf(Path(d) / "wheat.paf", CASES["shadow"][1])
            loc = rl.build_reference_locality({"ds": path}, {("ds", "shadow"): M}, AXES, scopes={"ds": scope})
            self.assertEqual(loc.profiles["ds", "shadow"]["cls"], "short_or_repeat_abstain")
            self.assertEqual(loc.authorize_donor_interval("ds", "shadow", 0, 100_000, "chr1A", "addition").status,
                             "fallback")

    def test_window_sources_part_index_deep_stderr_and_server_alignment_receipt(self):
        win = self.receipt(window_sources=[{"part_index": 0}, {"part_index": 1}])
        win_scope = self.scope(self.WRAPPER, win)
        self.assertEqual((win_scope["index_part_count"], win_scope["multipart"], win_scope["secondary_limit"]),
                         (2, True, 0))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = root / "runs" / "ds_vs_ref"
            ref = root / "data/reference/ref.fa"
            run_dir, ref = self.run_dir(root, self.WRAPPER.format(run=run, ref=ref), self.receipt())
            deep = run_dir / "attempt/selective/ordinary/part0"
            deep.mkdir(parents=True)
            (deep / "native.stderr").write_text(
                "[M::main::1.0] loaded/built the index for 11 target sequence(s)\n"
                "[M::main::9.0] loaded/built the index for 10 target sequence(s)\n"
            )
            deep_scope = rl.receipt_scope(run_dir, ref, 1000, paf_sha256="abc")
            self.assertEqual((deep_scope["index_part_count"], deep_scope["multipart"], deep_scope["secondary_limit"]),
                             (2, True, 0))
            # Verify server_alignment.alignment_policy_receipt emits index_part_count.
            import sys
            lcr = str(Path(__file__).resolve().parents[1] / "tools/long_cigar_recovery")
            if lcr not in sys.path:
                sys.path.insert(0, lcr)
            import server_alignment as sa
            fake_result = {
                "native": {"paf": str(deep / "native.paf"), "paf_sha256": "p", "execution": {"command": ["minimap2", "-x", "asm10"]}},
                "parts": [], "native_reviews": [], "plan": {"native_queries": [], "long_queries": []},
            }
            fake_runtime = {"files_sha256": {"a.py": "0" * 64}}
            emitted = sa.alignment_policy_receipt(fake_result, fake_runtime, {}, "native", "abc")
            self.assertEqual(emitted["index_part_count"], 2)
            fake_win = {
                "native": {"paf": str(run_dir / "nope.paf"), "paf_sha256": "p", "execution": {"command": ["minimap2", "-x", "asm10"]}},
                "parts": [{"kind": sa.ap.POLICY, "query": "q", "part_index": 1, "sha256": "x", "receipt_sha256": "y",
                           "identity": {"core_bases": 1, "context_bases": 1, "mid_occ": 1, "preset": "asm10", "candidate_policy": "c"}}],
                "native_reviews": [], "plan": {"native_queries": [], "long_queries": []},
            }
            emitted_win = sa.alignment_policy_receipt(fake_win, fake_runtime, {}, "approx", "abc")
            self.assertEqual(emitted_win["index_part_count"], 2)

    def test_legacy_direct_minimap2(self):
        base = "cd {run}\nminimap2 -c -x asm10 {extra}../../data/reference/ref.fa ds.fa > result.paf\n"
        self.assertEqual(self.scope(base.replace("{extra}", ""))["secondary_limit"], 50)
        self.assertEqual(self.scope(base.replace("{extra}", "-N 5 "))["secondary_limit"], 5)
        self.assertEqual(self.scope(base.replace("{extra}", "-K 500M "))["secondary_limit"], 50)
        self.assertEqual(self.scope(base.replace("{extra}", "-I 4G "), bases=5_000_000_000)["secondary_limit"], 0)
        self.assertEqual(self.scope(base.replace("{extra}", "--secondary=no "))["secondary_limit"], 0)
        self.assertEqual(self.scope(base.replace("{extra}", "--weird "))["secondary_limit"], 0)
        self.assertEqual(self.scope("cd {run}\nminimap2 -c -x asm10 other.fa ds.fa\n")["secondary_limit"], 0)
        self.assertEqual(self.scope("cd {run}\nminimap2 -c -x map-ont ../../data/reference/ref.fa ds.fa\n")["secondary_limit"], 0)

    def test_v1_locus_parser_is_unchanged(self):
        from server.tools.lgz_core.donor_assignment_policy import LocusEvidence

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "metadata").mkdir()
            (root / "metadata/reference.tsv").write_text("reference_name\tfasta_relpath\nref\tdata/reference/ref.fa\n")
            command = "cd {run}\nminimap2 -c -x asm10 ../../data/reference/ref.fa ds.fa > result.paf\n"
            run, ref = self.run_dir(root, command.format(run=root / "runs/ds_vs_ref"))
            from server.tools.lgz_core.common import sha256_file

            locus = LocusEvidence(root, {}, [{"path": "runs/ds_vs_ref/command.sh", "sha256": sha256_file(run / "command.sh")}])
            locus.reference = {"chr1": "ACGT"}
            self.assertEqual(locus.secondary_limit("ds"), 5)  # historical hardcoded cap
            locus.receipt_v2 = True
            locus.competition.clear()
            self.assertEqual(locus.secondary_limit("ds"), 50)


class ScaleTests(unittest.TestCase):
    def test_many_rows_classify_in_seconds(self):
        rng = random.Random(3)
        lines = []
        lengths = {}
        for i in range(400):
            n = 2 * M
            lengths["ds", f"q{i}"] = n
            for j in range(50):
                qs = j * 40_000
                t = "chr1" if j < 35 else "chr2"
                lines.append(paf(f"q{i}", n, qs, qs + 39_000, "+", t, qs, qs + 39_000, mq=rng.choice([0, 60, 60])))
        with tempfile.TemporaryDirectory() as d:
            path = write_paf(Path(d) / "big.paf", lines)
            started = time.monotonic()
            locality = rl.build_reference_locality({"ds": path}, lengths, AXES)
            self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(len(locality.profiles), 400)


if __name__ == "__main__":
    unittest.main()
