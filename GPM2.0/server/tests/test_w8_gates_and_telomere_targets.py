"""Synthetic, in-memory admission proofs and tiny FASTA/controlled tool fixtures."""
from collections import Counter
import json
import random
import unittest
from unittest.mock import patch

from telomere_fixture import BODY, Case, RULES, SUPPORT, TRACT
import post_lgz_telseeker as seeker
import telomere_batch as batch
from telomere_config import save as save_tel_request
import telomere_report
import test_telomere_batch
from test_refinement_admission import Genome, _MemoryCatalog
from refinement_admission import (
    TANDEM_REPEAT_COLLAPSE, assess_tandem_repeat_collapse, degap_family_proposal,
    filter_tandem_repeat_collapses, homologous_overlap,
)
from refinement_path import Edit, Gap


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

    def test_stale_prior_run_invalidated_when_discordant_targets_added(self):
        seq = TRACT + BODY
        parent, lineage, seal, req1, _ = test_telomere_batch.Batch._setup_batch_fixture(self, sequence=seq)
        # Simulate Wave 7 workspace where chr1.R was discordant/skipped (batch skipped_no_unresolved_ends).
        self.write_q3("recovered", "already_present")
        stale_calls = []

        def execute_w8(tool, layout, job, parent, counts, groups, threads):
            stale_calls.append((tool, list(counts["targets"])))
            result = job / "extended.fa"
            result.write_bytes(b">chr1\n" + seq + TRACT + b"\n")
            evidence = {"chr1.R": dict(net=len(TRACT), **SUPPORT)}
            return result, "completed", evidence, {"target_ends": list(counts["targets"])}

        with (patch.object(batch, "resolve", return_value=(parent, lineage, dict(seal))),
              patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES),
              patch.object(batch, "census", side_effect=batch.baseline_census),
              patch.object(batch, "execute", side_effect=AssertionError("Wave 7 skipped run should not execute"))):
            self.assertEqual(batch.run(self.layout, self.lock, req1, 1), 0)
        w7_state = batch.current(self.layout)
        self.assertEqual(w7_state["tools"]["degap"]["status"], "skipped_no_unresolved_ends")

        # Re-run on the same workspace with Wave 8 census: must invalidate stale skipped batch and execute all 3 tools.
        req2 = save_tel_request(self.layout.root, {"--telomere-tools": [["all"]]}, "run2", req1["groups"])
        with (patch.object(batch, "resolve", return_value=(parent, lineage, dict(seal))),
              patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES),
              patch.object(batch, "execute", execute_w8)):
            self.assertEqual(batch.run(self.layout, self.lock, req2, 1), 0)
        self.assertEqual(sorted(stale_calls), [(t, ["chr1.R"]) for t in ("degap", "teloclip", "telocomp")])

        # Now simulate a stale published batch whose recipes only targeted ["chr1.L"] (missing chr1.R).
        w8_state = batch.current(self.layout)
        stale_counts = {
            "motif": "TTAGGG",
            "targets": ["chr1.L", "chr1.R"],
            "skip": None,
            "counts": {"TTAGGG": 1},
        }
        self.assertFalse(batch._can_reuse_published_batch(self.layout, req2, lineage, w8_state["seal"], stale_counts, w8_state))

        # Stale skipped_no_canonical_hits state without target_ends (pre-Wave 8) must also invalidate.
        stale_skip_state = dict(w7_state)
        stale_skip_state.pop("target_ends", None)
        stale_skip_state["tools"] = {t: {"status": "skipped_no_canonical_hits"} for t in w7_state["tools"]}
        skip_counts = {"motif": None, "targets": ["chr1.L", "chr1.R"], "skip": "skipped_no_canonical_hits", "counts": {}}
        self.assertFalse(batch._can_reuse_published_batch(self.layout, req2, lineage, w7_state["seal"], skip_counts, stale_skip_state))

    def test_overview_report_distinguishes_absent_parent_from_q3_already_present(self):
        comp = {
            "parent": {"parent_id": "lgz"},
            "denominator": 1,
            "motif_votes": {"TTAGGG": 1},
            "census": {
                "before": {
                    "chr1.L": {"present": True, "window_start": 0, "window_end": 5000},
                    "chr1.R": {"present": False, "window_start": 5000, "window_end": 10000},
                },
                "targets": ["chr1.R"],
            },
            "tools": {"degap": {"status": "published", "new_positive": 1, "final_positive": 2, "accepted_bp": 500}},
            "ends": [
                {"tool": "degap", "chrom": "chr1", "side": "L", "q3_status": "recovered", "parent_present": True,
                 "target": False, "decision": "unchanged", "reason": "no_candidate", "final_present": True},
                {"tool": "degap", "chrom": "chr1", "side": "R", "q3_status": "already_present", "parent_present": False,
                 "target": True, "decision": "accepted", "reason": "verified_terminal_addition",
                 "native_delta_bp": 500, "accepted_delta_bp": 500, "final_present": True},
            ],
        }
        html = telomere_report.overlay("<main>ok</main>", "a" * 32, comp)
        self.assertIn("Absent in parent · Target", html)
        self.assertIn("Historical Q3 status", html)
        import re
        m = re.search(r'<script type="application/json" id="auto-tel-data">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m)
        embedded = json.loads(m.group(1))
        rec_r = embedded["ends"]["chr1.R"]["by_tool"]["degap"]
        self.assertEqual(rec_r["q3_status"], "already_present")
        self.assertFalse(rec_r["parent_present"])
        self.assertTrue(rec_r["target"])
        self.assertEqual(rec_r["bucket"], "admitted")

    def test_standalone_skips_when_all_present_in_fasta_or_motif_ambiguous(self):
        baseline = self.layout.path("05_final/" + self.layout.result_prefix + ".lgz.fa")
        baseline.parent.mkdir(parents=True, exist_ok=True)
        # All ends present in FASTA even though Q3 claimed unresolved -> skip without touching reads.
        self.write_q3("unresolved", "unresolved")
        baseline.write_bytes(b">chr1\n" + TRACT + BODY + TRACT + b"\n")
        with (patch.object(seeker.q3, "load_locked_telomere_rules", return_value=RULES),
              patch.object(seeker, "prepare_native_reads", side_effect=AssertionError)):
            res_present = seeker.evaluate_locked(self.layout.root, self.dir / "eval_present", self.dir / "scratch1", {})
        self.assertEqual(res_present["status"], "no_unresolved_ends")
        self.assertEqual(res_present["target_ends"], [])
        self.assertEqual((res_present["q3_unresolved"], res_present["before_present"]), (2, 2))

        # Ambiguous motif votes across two chromosomes while one end is absent -> ambiguous_motif, targets preserved.
        rules = RULES + [dict(rule_id="other", motif="TCAGG", chromosome_min_repeat=5, donor_min_repeat=5, min_telomere_bp=25)]
        other_tract = b"TCAGG" * 20
        path = self.layout.path("grt/evidence/step3/terminal_status.tsv")
        with path.open("w") as out:
            out.write("chr\tterminal\tfinal_status\tmatched_rule_ids_json\n")
            out.write('chr1\t5prime\talready_present\t["animal"]\n')
            out.write('chr1\t3prime\talready_present\t["animal"]\n')
            out.write('chr2\t5prime\talready_present\t["other"]\n')
            out.write('chr2\t3prime\talready_present\t["other"]\n')
        baseline.write_bytes(b">chr1\n" + TRACT + BODY + b"\n>chr2\n" + other_tract + BODY + b"\n")
        with (patch.object(seeker.q3, "load_locked_telomere_rules", return_value=rules),
              patch.object(seeker, "prepare_native_reads", side_effect=AssertionError)):
            res_ambig = seeker.evaluate_locked(self.layout.root, self.dir / "eval_ambig", self.dir / "scratch2", {})
        self.assertEqual(res_ambig["status"], "ambiguous_motif")
        self.assertEqual(res_ambig["target_ends"], ["chr1.R", "chr2.R"])
        self.assertEqual(res_ambig["motif_counts"], {"TTAGGG": 1, "TCAGG": 1})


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

    def test_external_contig_and_malformed_bridge_do_not_get_native_bypass(self):
        unit = "ACGTTAGTGC"
        fill = unit * 2500  # 25 kb >= 20 kb threshold
        flank = unit * 500
        baseline = Genome("chr", flank + "N" * 100 + flank)
        catalog = _MemoryCatalog({("patch", "fill"): fill})
        rep = dict(dataset="patch", contig="fill", start=1, end=len(fill), orientation="+")
        for ev in (
            {"bridge": {"bridge_method": "external_contig_bridge", "confidence_tier": "single_molecule"}},
            {"bridge": []},
            {"bridge": ""},
            {"assembly_bridge_source": {"contig": "ext1"}},
        ):
            with self.subTest(ev=ev):
                edit = Edit("id", "degap", "chr", len(flank), len(flank) + 100, rep, ("g",), "job", ev)
                kept, rejected = filter_tandem_repeat_collapses([edit], baseline, catalog, tool="degap")
                self.assertEqual(kept, [])
                self.assertEqual(rejected[0]["reason"], TANDEM_REPEAT_COLLAPSE)
        # Native DEGAP fill (no bridge or spanning_read_single) >= 20 kb bypasses cleanly.
        for ev in ({}, {"bridge": None}, {"bridge": {"bridge_method": "spanning_read_single"}}):
            with self.subTest(native_ev=ev):
                edit = Edit("id", "degap", "chr", len(flank), len(flank) + 100, rep, ("g",), "job", ev)
                kept, rejected = filter_tandem_repeat_collapses([edit], baseline, catalog, tool="degap")
                self.assertEqual((len(kept), rejected), (1, []))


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

    def test_adversarial_tandem_monomers_and_invalid_spans_rejected(self):
        # Pure tandem monomers of period 5..20 bp have every 21-mer occurring >>4 times.
        for period in (5, 10, 20):
            monomer = self.dna(period)
            right = (monomer * (2400 // period + 1))[:2400]
            # 1-monomer length shift makes it non-exact while keeping 0.95..1.05 ratio.
            left = right + monomer
            with self.subTest(period=period):
                self.check(left, right, False)
        # Non-int, bool, negative, zero, huge, and mismatched left_overlap values are rejected.
        seq = self.dna(1000)
        for bad_span in (-10, 0, True, False, 1000.0, "1000", 10_000_000):
            with self.subTest(bad_span=bad_span):
                self.check(seq, seq, False, span=bad_span)
        # Direct negative start offsets must fail closed.
        g = Genome("chr", seq + "N" * 50 + seq)
        self.assertFalse(homologous_overlap(g, "chr", -500, 1050, 500, 500))
        self.assertFalse(homologous_overlap(g, "chr", 0, -500, 500, 500))
        self.assertFalse(homologous_overlap(g, "chr", True, 1050, 500, 500))
        # Mismatched junction vs bridge.source left_overlap and falsy non-dict bridge/source fail closed.
        prefix, suffix = self.dna(800), self.dna(800)
        g0, trim = len(prefix + seq), len(seq)
        g1 = g0 + 50
        base_genome = Genome("chr", prefix + seq + "N" * 50 + seq + suffix)
        full_genome = Genome("full", prefix + seq + suffix)
        for extra in (
            {"junction_ov": trim, "bridge": {"source": {"left_overlap": trim - 1}}},
            {"junction_ov": trim, "bridge": []},
            {"junction_ov": trim, "bridge": {"source": []}},
        ):
            junction = dict(mode="overlap", gap_length=-trim, overlap_trim=trim, left_replace_bases=0,
                            right_replace_bases=trim, flank_length_delta=0, policy={"version": "test"},
                            left_overlap=extra["junction_ov"])
            row = dict(chromosome="chr", gap_start=g0 + 1, gap_end=g1, gap_len=50, filled=True,
                       left_flank_len=g0, right_flank_len=len(seq + suffix), replace_start=g0,
                       replace_end=g1 + trim - 1, replace_len=50 + trim, junction=junction,
                       bridge=extra["bridge"])
            edit, reason = degap_family_proposal(
                row, base_genome, None, full_genome, [Gap("g", "chr", g0, g1)],
                source_dataset="patch", native_job="sealed", artifact_sha256="a" * 64, junction_policy="test",
            )
            self.assertIsNone(edit)
            self.assertEqual(reason, "unproven_native_overlap")
