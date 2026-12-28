"""Small deterministic Step 3 fixtures; no read mapping or genome inputs."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.tests import test_grt_prepare_inputs as prep_fixture
from server.tests import test_w1b_step2_step3_policy_safety as safety
from server.tests.test_q0_admission import dna
from server.tools import lgz_prepare_inputs as prepare, lgz_step3 as tel

RULES = [dict(rule_id=str(i), motif=m, chromosome_min_repeat=15,
              donor_min_repeat=20, min_telomere_bp=500)
         for i, m in enumerate(("TTTAGGG", "CCCTAAA"))]
TRACT = "TTTAGGG" * 15
INTERRUPTED = "TTTAGGG" * 8 + "C" * 35 + "TTTAGGG" * 7


class PhysicalTipTests(unittest.TestCase):
    def test_freeze_uses_only_actual_tips_and_records_orientation(self):
        helper = prep_fixture.GrtPrepareInputsTests()
        with tempfile.TemporaryDirectory() as tmp:
            server = helper.make_server(Path(tmp))
            prep_fixture.write_fasta(server / "data/datasets/support.fa", [
                ("s_assigned", "T" * 1500),
                ("s_unplaced", "A" * 12000 + ("TTTAGGG" * 4 + "C") * 5 + "G" * 3000),
                ("s_tel_short", "A" * 6000 + "TTTAGGG" * 100 + "G" * 6000),
            ])
            result = helper.run_tool(server)
            self.assertEqual(result.returncode, 0, result.stderr)
            roles = {r["contig_name"]: r for r in prep_fixture.read_tsv(server / "metadata/grt_contig_roles.tsv")}
            self.assertEqual(roles["s_tel_short"]["tel_donor_eligible"], "false")
            self.assertEqual(roles["s_unplaced"]["tel_donor_eligible"], "true")
            checkpoint = json.loads((server / prepare.DONOR_CHECKPOINT).read_bytes())
            members = prep_fixture.read_tsv(server / "metadata/grt_donor_members.tsv")
            member, = [m for m in members if m["donor_set_id"] == checkpoint["tel_donor_set_id"]]
            self.assertEqual(member["contig_name"], "s_unplaced")
            profiles = checkpoint["tel_physical_tips"][member["member_id"]]
            self.assertEqual(list(profiles), ["3prime"])
            self.assertEqual(profiles["3prime"]["strict_bp"], 0)
            self.assertGreater(profiles["3prime"]["step3_bp"], 0)

    def test_tip_windows_share_locked_rule_thresholds(self):
        tips = prepare.physical_telomere_tips(TRACT + "A" * 12000 + INTERRUPTED + "A" * 3000, RULES)
        self.assertEqual(set(tips), {"5prime", "3prime"})
        self.assertEqual(tips["5prime"]["step3_bp"], 105)
        self.assertEqual(tips["3prime"]["strict_bp"], 0)
        self.assertFalse(prepare.has_telomere_signal(INTERRUPTED.replace("C" * 35, "C" * 36) + "A" * 10000, RULES))
        self.assertFalse(prepare.has_telomere_signal("A" * 6000 + TRACT * 6 + "A" * 6000, RULES))
        custom = [dict(RULES[0], chromosome_min_repeat=200)]
        self.assertEqual(prepare.physical_telomere_tips(TRACT * 6 + "A" * 6000, custom)["5prime"]["strict_bp"], 630)

    def test_isolated_perfect_cluster_must_fit_the_outer_five_kb(self):
        for terminal in ("5prime", "3prime"):
            for distance in (2001, 3000, 5000 - len(TRACT), 5001):
                tail, body = "C" * distance, "A" * 15000
                seq = tail + TRACT + body if terminal == "5prime" else body + TRACT + tail
                signal = tel.candidate_terminal_signal(seq, terminal, RULES)
                self.assertEqual(signal["present"], distance < 5000)
                if signal["present"]:
                    self.assertEqual(signal["max_telomere_bp"], len(TRACT))

    def test_reverse_record_and_capped_extract_are_distinct(self):
        seq = "A" * 20000 + TRACT
        member = dict(member_id="m", dataset_name="s", contig_name="x", source_start=1,
                      source_end=len(seq), orientation="+")
        def candidate(orientation, cap):
            hit = dict(ref_record="r", ref_min=1001, ref_max=19000, ref_aligned=18000,
                       query_min=1, query_max=18000, query_aligned=18000, orientation=orientation,
                       line_number=1, identity=1.)
            with patch.object(tel, "MAX_EXTRACT_LENGTH", cap):
                c, = tel.extract_terminal_candidates("C", "5prime", "o", [hit], {"r": member},
                                                     {"r": seq}, RULES, lazy=True)
            return c
        c = candidate("-", 2000)
        self.assertEqual((c["outcome"], c["physical_tip"]), ("candidate", "3prime"))
        self.assertEqual(candidate("+", 2000)["reason"], "telomere_repeat_not_at_external_end")
        truncated = candidate("-", 1000)
        self.assertEqual(truncated["reason"], "terminal_extract_truncated_before_tip")
        self.assertEqual(truncated["telomere_bp"], 0)


class InwardAnchorTests(unittest.TestCase):
    def anchor(self, query, target=None, *, left=True, ops=None):
        target = query if target is None else target
        h = dict(strand="+", a=0, b=len(query), c=0, d=len(target), ops=ops or [(len(query), "M")])
        return tel._discriminating_anchor(h, query, target, left)

    def test_subtelomeric_repeat_then_spaced_unique_islands_both_ends(self):
        for distance in (5000, 10800):
            seq = "ACGT" * (distance // 4) + dna(300, 1) + "ACGT" * 425 + dna(300, 2) + "A" * 7000
            target = seq[:150] + "A" + seq[151:]
            self.assertTrue(self.anchor(seq, target))
            self.assertTrue(self.anchor(seq[::-1], target[::-1], left=False))
            self.assertFalse(self.anchor(seq[:distance+300]))

    def test_near_cut_quality_and_continuity_before_new_anchor(self):
        seq = "A" * 5000 + dna(4000, 4)
        self.assertTrue(self.anchor(seq, "A" + "C" * 150 + seq[151:]))
        self.assertFalse(self.anchor(seq, "A" + "C" * 151 + seq[152:]))
        self.assertFalse(self.anchor(seq, "A" * 4989 + seq[5000:],
                                     ops=[(2000, "M"), (11, "I"), (6989, "M")]))
        self.assertTrue(self.anchor(seq, "A" * 4994 + seq[5000:],
                                    ops=[(4000, "M"), (6, "I"), (4994, "M")]))
        self.assertFalse(self.anchor("A" * 25000 + dna(15000, 3)))

    def test_noisy_tandem_walk_requires_continuity_and_prefix_identity(self):
        repeat = "ACGT" * 3000
        islands = dna(250, 11) + "ACGT" * 400 + dna(250, 12)
        for gap, stride, accepted in ((11, 25, True), (50, 25, True), (51, 25, False), (12, 10, False)):
            # Two small indels and ~4% substitutions after the clean 3 kb.
            target = list(repeat)
            for i in range(3000, len(repeat), stride):
                target[i] = "T" if target[i] != "T" else "A"
            target = "".join(target) + islands
            query = repeat[:5000] + "C" * gap + repeat[5000:9000] + "A" * 25 + repeat[9000:] + islands
            ops = [(5000, "M"), (gap, "I"), (4000, "M"), (25, "I"), (3000 + len(islands), "M")]
            self.assertEqual(self.anchor(query, target, ops=ops), accepted)
            self.assertEqual(self.anchor(target[::-1], query[::-1], left=False,
                                         ops=[(n, "D" if op == "I" else op) for n, op in reversed(ops)]), accepted)

    def test_rc_copy_cannot_supply_unique_words(self):
        island = dna(25000, 700)
        self.assertFalse(self.anchor(island + tel.reverse_complement(island) + dna(2000, 90)))

    def test_short_inverted_addition_is_not_rescued_by_further_unique_words(self):
        q2 = dna(16000, 77)
        helper = safety.TerminalTests()
        for end in ("5prime", "3prime"):
            ext = (helper.tip + tel.reverse_complement(q2[:4900]) if end == "5prime"
                   else tel.reverse_complement(q2[-4900:]) + helper.tip)
            c = helper.validate(helper.fixture(end, q2, ext))
            self.assertEqual(c["reason"], "terminal_anchor_not_discriminating")

    def test_supplementary_inverted_copy_veto_survives_single_line_replay(self):
        helper = safety.TerminalTests()
        q2 = dna(52000, 500)
        extension = helper.tip + tel.reverse_complement(q2[:49000])
        c, member, _, donor = helper.fixture("5prime", q2, extension)
        prefix = f'{c["candidate_id"]}\t{len(donor)}\t'
        # Some near-cut words may be unique even when most of the addition is duplicated.
        lines = [prefix + f'{len(extension)}\t{len(donor)}\t+\tT\t52000\t0\t52000\t52000\t52000\t60\tcg:Z:52000M',
                 prefix + f'{len(helper.tip)}\t{len(extension)}\t-\tT\t52000\t0\t49000\t49000\t49000\t60\tcg:Z:49000M']
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hits.paf"
            path.write_text("\n".join(lines) + "\n")
            rows = tel.parse_candidate_paf(path, c, "T", len(q2), 0, len(q2))
        tel.validate_candidate_alignment(c, rows[:1], member, len(donor), len(q2), q2_sequence=q2, rules=helper.rules)
        self.assertEqual(c["reason"], "terminal_addition_duplicates_retained_q2")
        self.assertEqual(c["alignment_failures"][0]["duplicate_line"], 2)


def assay(**sections):
    return dict(schema="lgz_reads_assay_v1", reads_present=True, **sections)


class ReadsAndDiagnosticsTests(unittest.TestCase):
    def splice_fixture(self, tail, *, cluster_offset=0, terminal="5prime", conserved=False):
        helper = safety.TerminalTests()
        left = terminal == "5prime"
        tract = TRACT if cluster_offset else ""
        pad = "C" * cluster_offset
        body = dna(15000-len(tract)-cluster_offset, 11)
        overlap = pad + tract + body if left else body + tract + pad
        spacer = ("G" if conserved else "C") * max(5500, tail)
        extension = helper.tip + spacer if left else spacer + helper.tip
        c, member, q2, donor = helper.fixture(terminal, overlap, extension, tail=tail)
        a, t = (len(extension), tail) if left else (0, 0)
        raw = (f'{c["candidate_id"]}\t{len(donor)}\t{a}\t{a+15000}\t+\tT\t{len(q2)}\t{t}'
               f'\t{t+15000}\t15000\t15000\t60\tcg:Z:15000M')
        row = dict(raw_line=raw, query_start0=a, query_end0=a+15000, target_start=t+1,
                   target_end=t+15000, strand="+", mapq=60, identity=1., overlap=15000, line_number=1)
        return c, member, q2, donor, row

    def displaced(self, tail, *, support=None, extra_failure=False, flank=None, **kwargs):
        c, member, q2, donor, row = self.splice_fixture(tail, **kwargs)
        rows = [row]
        if extra_failure:
            rows.append(dict(row, line_number=2, target_start=6001))
        reads = assay(terminal_support={c["candidate_id"]: support}, flank_trims=flank or {}) if support else None
        tel.validate_candidate_alignment(c, rows, member, len(donor), len(q2),
                                         q2_sequence=q2, rules=safety.TerminalTests.rules, reads_assay=reads)
        return c

    def test_reads_alternative_is_bounded_and_specific_to_splice(self):
        support = dict(supported=True, seam_span=3, tip_trim_bp=1811, reason="supported")
        for flush_tail in (28, 100):
            self.assertEqual(self.displaced(flush_tail)["outcome"], "candidate")
        for tail in (101, 2612, 5000):
            self.assertEqual(self.displaced(tail, conserved=True)["outcome"], "candidate")
            self.assertEqual(self.displaced(tail)["reason"], "terminal_displaced_tip_not_conserved")
        for peak in (1791, 1805, 1811, 1831):
            self.assertEqual(self.displaced(1811, support=dict(support, tip_trim_bp=peak))["outcome"], "candidate")
        for change in (dict(seam_span=2), dict(supported=False), dict(tip_trim_bp=0), dict(spanning_reads=1),
                       dict(tip_trim_bp=1750), dict(tip_trim_bp=1790), dict(tip_trim_bp=1832)):
            self.assertEqual(self.displaced(1811, support=dict(support, **change))["outcome"], "rejected")
        self.assertEqual(self.displaced(1811, support=support, extra_failure=True)["outcome"], "rejected")

    def test_long_internal_cluster_tail_requires_a_matching_zero_span_trim_and_seam(self):
        for tail in (5001, 6011, 9988, 12000, 12001):
            peak = tail - 6
            support = dict(supported=True, seam_span=4, tip_trim_bp=peak)
            proof = dict(reason="supported", peak_bp=peak, clip_reads=5, spanning_reads=0)
            def check(support, evidence=proof):
                flank = {"3prime": dict(L=peak, evidence={"L": evidence})}
                return self.displaced(tail, terminal="3prime", support=support, cluster_offset=1, flank=flank)
            self.assertEqual(self.displaced(tail, conserved=True)["reason"], "terminal_overlap_too_internal")
            self.assertEqual(check(dict(support, seam_span=2))["outcome"], "rejected")
            self.assertEqual(check(support, dict(proof, spanning_reads=1))["outcome"], "rejected")
            self.assertEqual(check(dict(support, tip_trim_bp=tail-21))["outcome"], "rejected")
            result = check(support)
            self.assertEqual(result["outcome"], "candidate" if tail <= 12000 else "rejected")
            if tail <= 12000:
                self.assertEqual(result["terminal_read_proof"]["flank_trim"], proof)
                self.assertEqual(result["q2_displaced_bp"], tail)

    def test_seam_alone_cannot_replace_a_tip_but_a_verified_flank_can(self):
        support = dict(supported=True, seam_span=4, tip_trim_bp=0)
        self.assertEqual(self.displaced(1811, support=support)["outcome"], "rejected")
        proof = dict(reason="supported", peak_bp=1805, spanning_reads=0)
        flank = {"5prime": dict(R=1805, evidence={"R": proof})}
        self.assertEqual(self.displaced(1811, support=support, flank=flank)["outcome"], "candidate")
        self.assertEqual(self.displaced(6011, support=support, cluster_offset=1)["outcome"], "rejected")
        unrelated = self.displaced(6011, terminal="3prime", support=dict(support, tip_trim_bp=6011), cluster_offset=100)
        self.assertEqual(unrelated["reason"], "internal_telomere_outer_tail_unverified")

    def test_probe_panel_is_bounded_and_empty_panel_never_streams_reads(self):
        def run(tail, *, rejected=False, off_axis=False, conserved=False):
            c, _, q2, _, row = self.splice_fixture(tail, terminal="3prime", conserved=conserved)
            if rejected:
                c.update(outcome="rejected", reason="donor_in_foreign_arm")
            if off_axis:
                c["screen_record_end"] -= 101
            tips = [dict(chr="C", object_id=c["object_id"], initial_status="missing_telomere")]
            with patch.object(tel, "has_raw_reads", return_value=True), \
                    patch.object(tel, "run_lgz_reads_assay", return_value=assay()) as runner:
                tel._auto_step3_reads_assay(Path("."), Path("."), tips, [(c, None, False, [row], None)],
                                            {"C": q2}, "synthetic", 1)
            return runner
        for tail in (1811, 6011, 9988, 12000):
            runner = run(tail)
            runner.assert_called_once()
            probe, = runner.call_args.kwargs["terminal_probes"]
            flank, = runner.call_args.kwargs["gap_flanks"]
            self.assertEqual((probe["side"], probe["seam"]), ("L", 10000))
            self.assertTrue(flank["L"].endswith("G" * tail))
            self.assertGreaterEqual(len(flank["L"]), tail + 3000)
        for runner in (run(100), run(12001), run(1811, conserved=True), run(9988, rejected=True),
                       run(6011, off_axis=True)):
            runner.assert_not_called()

    def test_internal_cluster_requires_exact_side_and_explicit_zero_spans(self):
        for terminal, side, tail in (("5prime", "R", 5400), ("3prime", "L", 6011), ("3prime", "L", 9989)):
            seq = "C" * tail + TRACT + "A" * 16000 if side == "R" else "A" * 16000 + TRACT + "C" * tail
            path = [safety._src("ds", "src", len(seq))]
            def trim(proof, *, amount=tail, protected=()):
                evidence = assay(flank_trims={"o": {side: amount, "evidence": {side: proof}}})
                return tel.trim_internal_telomere_tail(path, seq, terminal, RULES, "o", protected=protected,
                                                        reads_assay=evidence)
            info = tel.internal_telomere_tail(seq, terminal, RULES, "o")
            self.assertEqual((info["tail_bp"], info["trim_authorized"]), (tail, False))
            proof = dict(reason="supported", peak_bp=tail, clip_reads=6, spanning_reads=0)
            self.assertIs(trim(dict(proof, spanning_reads=1)), path)
            self.assertIs(trim(dict(reason="supported")), path)
            self.assertIs(trim(proof, amount=tail-1), path)
            self.assertIs(trim(proof, protected=[(1, len(seq))]), path)
            result = trim(proof)
            expected = seq[tail:] if side == "R" else seq[:-tail]
            self.assertEqual(tel.path_sequence(result, {("ds", "src"): seq}), expected)
            self.assertEqual(path[0]["length"], len(seq))
        self.assertIsNone(tel.internal_telomere_tail("A" * 15001 + TRACT, "5prime", RULES, "o"))

    def test_terminal_ledger_keeps_all_candidates_and_failed_alignment_lines(self):
        c = self.displaced(500, extra_failure=True)
        self.assertEqual([f["reason"] for f in c["alignment_failures"]],
                         ["terminal_displaced_tip_not_conserved", "terminal_overlap_too_internal"])
        other = dict(c, candidate_id="c2", reason="donor_in_foreign_arm", alignment_failures=[])
        rows = [dict(chr="C", terminal=side, object_id=side, initial_status=status, reason="")
                for side, status in (("5prime", "missing_telomere"), ("3prime", "present"))]
        tel.build_events_usage_attempts("run", ["C"], {"C": "A" * 6000}, {"C": "A" * 6000},
                                        "q2", "q3", rows, [c, other], {}, "dtel")
        self.assertEqual(rows[0]["final_status"], "unresolved")
        failures = {r["candidate_id"]: r for r in rows[0]["candidate_failures"]}
        self.assertEqual(failures["c2"]["reason"], "donor_in_foreign_arm")
        self.assertEqual(len(failures[c["candidate_id"]]["alignment_failures"]), 2)
