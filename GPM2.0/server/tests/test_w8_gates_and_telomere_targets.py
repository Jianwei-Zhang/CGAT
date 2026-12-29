"""Synthetic, in-memory admission proofs and tiny FASTA/controlled tool fixtures."""
from collections import Counter
import json
import random
import unittest
from unittest.mock import patch

from telomere_fixture import BODY, Case, RULES, SUPPORT, TRACT
import post_lgz_telseeker as seeker
import telomere_batch as batch
import test_telomere_batch
from test_refinement_admission import Genome
from refinement_admission import (
    TANDEM_REPEAT_COLLAPSE, assess_tandem_repeat_collapse, degap_family_proposal,
)
from refinement_path import Gap


class ParentTargets(Case):
    def write_q3(self, left, right, name="chr1"):
        path = self.layout.path("grt/evidence/step3/terminal_status.tsv")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as out:
            out.write("chr\tterminal\tfinal_status\tmatched_rule_ids_json\n")
            for side, status in (("5prime", left), ("3prime", right)):
                ids = [] if status == "unresolved" else ["animal"]
                out.write(f"{name}\t{side}\t{status}\t{json.dumps(ids)}\n")

    def test_all_tools_attempt_discordant_end_and_publish_eligible_patch(self):
        seq = TRACT + BODY
        parent, lineage, seal, request, _ = test_telomere_batch.Batch._setup_batch_fixture(self, sequence=seq)
        self.write_q3("recovered", "already_present")
        calls = {}

        def execute(tool, layout, job, parent, counts, groups, threads):
            calls[tool] = counts["targets"]
            result = job / "extended.fa"
            result.write_bytes(b">chr1\n" + seq + TRACT + b"\n")
            evidence = {"chr1.R": dict(net=len(TRACT), **SUPPORT)}
            return result, "completed", evidence, {"target_ends": counts["targets"]}

        with (patch.object(batch, "resolve", return_value=(parent, lineage, seal)),
              patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES),
              patch.object(batch, "execute", execute)):
            self.assertEqual(batch.run(self.layout, self.lock, request, 1), 0)
        self.assertEqual(calls, {tool: ["chr1.R"] for tool in ("degap", "teloclip", "telocomp")})
        state = batch.current(self.layout)
        comp = json.loads((self.layout.path(state["report"]) / "comparison.json").read_bytes())
        self.assertEqual((comp["denominator"], comp["attempted"]), (1, 1))
        self.assertEqual(comp["motif_votes"], {"TTAGGG": 1})
        self.assertEqual(comp["census"]["discordant"], ["chr1.R"])
        self.assertEqual(len(comp["ends"]), 6)
        for row in comp["ends"]:
            self.assertEqual(row["target"], not row["parent_present"])
            self.assertTrue(row["final_present"])
            if row["side"] == "R":
                self.assertEqual(row["q3_status"], "already_present")
                self.assertEqual(row["reason"], "verified_terminal_addition")
        for tool in calls:
            variant = state["immutable_variants"]["tel-lgz-" + tool]
            rows = json.loads((self.layout.path(variant["dir"]) / "candidate_rows.json").read_bytes())["rows"]
            self.assertEqual([(r["side"], r["target"], r["eligible"]) for r in rows],
                             [("L", False, False), ("R", True, True)])

    def test_parent_differs_from_q3_in_both_directions(self):
        self.write_q3("unresolved", "recovered", "chr")
        q3 = self.genome("original", BODY + TRACT)
        parent = self.genome("parent", TRACT + BODY)
        with patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES):
            _, counts = batch.census(self.layout, q3, parent)
        self.assertEqual(counts["targets"], ["chr.R"])
        self.assertEqual(counts["counts"], {"TTAGGG": 1})
        self.assertFalse(counts["discordant"])
        self.assertIsNone(counts["skip"])

    def test_no_votes_does_not_invent_a_motif_or_erase_targets(self):
        self.write_q3("already_present", "recovered", "chr")
        parent = self.genome("parent", BODY)
        with patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES):
            _, counts = batch.census(self.layout, parent, parent)
        self.assertEqual(counts["targets"], ["chr.L", "chr.R"])
        self.assertEqual(counts["skip"], "skipped_no_canonical_hits")

    def test_standalone_scans_before_skipping_and_keeps_q3_totals(self):
        self.write_q3("already_present", "recovered")
        baseline = self.layout.path("05_final/" + self.layout.result_prefix + ".lgz.fa")
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_bytes(b">chr1\n" + TRACT + BODY + b"\n")
        out = self.dir / "evaluation"
        with (patch.object(seeker.q3, "load_locked_telomere_rules", return_value=RULES),
              patch.object(seeker, "prepare_native_reads", return_value={"conversions": {}}),
              patch.object(seeker, "invocation", return_value=(["fixture"], {}, {})),
              patch.object(seeker.subprocess, "run") as run,
              patch.object(seeker, "native_output", return_value=(None, "no_connections"))):
            result = seeker.evaluate_locked(self.layout.root, out, self.dir / "scratch", {})
        run.assert_called_once()
        self.assertEqual((out / "target_ends.txt").read_text(), "chr1.R\n")
        self.assertEqual(result["motif_counts"], {"TTAGGG": 1})
        self.assertEqual((result["q3_unresolved"], result["q3_reported_present"], result["before_present"]), (0, 2, 1))

    def test_motif_families_vote_once_and_ties_stay_ambiguous(self):
        rules = RULES + [dict(rule_id="reverse", motif="CCCTAA"), dict(rule_id="other", motif="TCAGG")]
        rows = [dict(chr="chr", terminal="5prime", final_status="recovered", matched_rule_ids_json='["animal", "reverse"]'),
                dict(chr="chr", terminal="3prime", final_status="already_present", matched_rule_ids_json='["other"]')]
        for order in (rows, rows[::-1]):
            _, _, votes, motif = seeker.plan(order, rules)
            self.assertEqual(votes, {"TTAGGG": 1, "TCAGG": 1})
            self.assertIsNone(motif)


class RepeatScreen(unittest.TestCase):
    def screen(self, tool, n):
        unit = "ACGTTAGTGC"
        flank = unit * 500
        return assess_tandem_repeat_collapse((unit * (n // 10 + 1))[:n], flank, flank, tool=tool)

    def test_verified_native_threshold_and_precedence(self):
        for n in (20_000, 25_000, 92_019):
            with self.subTest(n=n):
                self.assertEqual(self.screen("degap", n), dict(reject=False, reason=None, tool="degap",
                                 bypass="degap_long_verified_fill", fill_length_bp=n))
        seq = "N" + "A" * 25_000
        self.assertEqual(assess_tandem_repeat_collapse(seq, tool="degap")["bypass"], "contains_non_acgt")
        self.assertEqual(assess_tandem_repeat_collapse(seq, tool="degap", certified_span=True)["bypass"],
                         "certified_multi_read_span")

    def test_short_native_and_other_tools_remain_screened(self):
        for tool in ("degap", "quartet", "lrgapcloser", "tgsgapcloser"):
            sizes = (500, 5000, 19_999) if tool == "degap" else (12, 254, 752, 2442, 16_000, 24_000)
            for n in sizes:
                with self.subTest(tool=tool, n=n):
                    result = self.screen(tool, n)
                    self.assertTrue(result["reject"])
                    self.assertEqual(result["reason"], TANDEM_REPEAT_COLLAPSE)


class NegativeOverlap(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(174)

    def dna(self, size):
        return "".join(self.rng.choices("ACGT", k=size))

    def check(self, left, right, accepted, *, bridge=False, span=None):
        prefix, suffix = self.dna(800), self.dna(800)
        g0, trim = len(prefix + left), len(right)
        g1 = g0 + 50
        junction = dict(mode="overlap", gap_length=-trim, overlap_trim=trim, left_replace_bases=0,
                        right_replace_bases=trim, flank_length_delta=0, policy={"version": "test"})
        row = dict(chromosome="chr", gap_start=g0 + 1, gap_end=g1, gap_len=50, filled=True,
                   left_flank_len=g0, right_flank_len=len(right + suffix), replace_start=g0,
                   replace_end=g1 + trim - 1, replace_len=50 + trim, junction=junction)
        span = len(left) if span is None else span
        if bridge:
            row["bridge"] = {"source": {"left_overlap": span}}
        else:
            junction["left_overlap"] = span
        edit, reason = degap_family_proposal(
            row, Genome("chr", prefix + left + "N" * 50 + right + suffix), None,
            Genome("full", prefix + left + suffix), [Gap("g", "chr", g0, g1)],
            source_dataset="patch", native_job="sealed", artifact_sha256="a" * 64, junction_policy="test",
        )
        self.assertEqual(reason, "accepted" if accepted else "unproven_native_overlap")
        if accepted:
            self.assertEqual((edit.start, edit.end, edit.replacement), (g0, g1 + trim, None))
        else:
            self.assertIsNone(edit)

    def test_internal_indel_and_scaled_end_clip(self):
        right = self.dna(8650)
        left = right[:4000] + "A" + right[4000:]
        for bridge in (True, False):
            self.check(left, right, True, bridge=bridge)
        self.check(self.dna(200) + left[200:], right, True)
        self.check(right[:80], right[:80], True)  # exact short overlap
        for span in (0, "8650", 8200, 9100):
            self.check(right, right, False, span=span)

    def test_long_repeat_without_unique_seeds(self):
        unit = self.dna(3450)
        mutated = list(unit)
        for i in range(50, len(unit), 100):
            mutated[i] = "A" if mutated[i] != "A" else "C"
        left, right = unit * 4, "".join(mutated) * 4
        for seq in (left, right):
            counts = Counter(seq[i:i + 21] for i in range(len(seq) - 20))
            self.assertEqual((len(seq), min(counts.values()), max(counts.values())), (13_800, 3, 4))
        self.check(left, right, True)
        self.check(unit[:450] * 4, "".join(mutated[:450]) * 4, False)
        self.check(unit * 6, "".join(mutated) * 6, False)

    def test_repeat_fallback_length_and_identity_boundaries(self):
        unit = self.dna(500)
        for changes in (20, 21):
            changed = unit[200:200 + changes].translate(str.maketrans("ACGT", "TGCA"))
            right = (unit[:200] + changed + unit[200 + changes:]) * 4
            self.check(unit * 4, right, changes == 20)

    def test_unrelated_inverted_and_low_identity_rejected(self):
        seq = self.dna(5000)
        rc = seq.translate(str.maketrans("ACGT", "TGCA"))[::-1]
        self.check(seq, self.dna(len(seq)), False)
        self.check(seq, rc, False)
        for width in (310, 650):
            changed = seq[1000:1000 + width].translate(str.maketrans("ACGT", "TGCA"))
            self.check(seq, seq[:1000] + changed + seq[1000 + width:], False)
