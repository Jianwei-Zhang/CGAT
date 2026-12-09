"""Regression tests for Q0 backbone continuity selection under GAP_SCALE = 100 (1%/gap)."""
import unittest

from server.tools.lgz_core.q0_breakpoints import SELECTOR
from server.tools.lgz_core.q0_dataset_backbone import GAP_SCALE, PathScore, guarded_select, select


def _components(count: int, prefix: str = "c") -> tuple[str, ...]:
    return tuple(f"{prefix}{i}" for i in range(count))


class Q0SelectorContinuityTests(unittest.TestCase):
    def test_constants_and_app_selector_contract(self):
        self.assertEqual(GAP_SCALE, 100)
        # Keep v3 to preserve GPM2.0/app/backend/src/grt_package/q0_provenance.rs compatibility.
        self.assertEqual(SELECTOR, "cgat-coverage-backbone-v3")

    def test_07_mhaesc_cm115055_1_protects_zero_gap_backbone(self):
        # 07_mhaESC CM115055.1: 0-gap 147.31 Mb vs 9-gap verkko shard pile 150.76 Mb (+2.3%).
        ref_len = 151_000_000
        ds1 = PathScore("DS1", _components(1, "ds1_"), 147_310_000, 147_310_000)
        ds3 = PathScore("DS3", _components(1, "ds3_"), 147_310_000, 147_310_000)
        ds4 = PathScore("DS4_verkko_all", _components(10, "ds4_"), 150_760_000, 150_760_000)
        self.assertEqual((ds1.gaps, ds3.gaps, ds4.gaps), (0, 0, 9))

        for pool, expected in (
            ([ds1, ds3, ds4], ds1),
            ([ds4, ds1, ds3], ds1),
            ([ds4, ds3, ds1], ds3),
        ):
            self.assertIs(select(pool, ref_len), expected)
            win, diag = guarded_select(pool, ref_len)
            self.assertIs(win, expected)
            self.assertIsNone(diag["reverted"])

    def test_07_mhaesc_cm115057_1_protects_two_gap_backbone(self):
        # 07_mhaESC CM115057.1: 2-gap 134.95 Mb vs 16-gap verkko shard pile 141.22 Mb (+4.4%).
        ref_len = 142_500_000
        ds1 = PathScore("DS1", _components(3, "ds1_"), 134_950_000, 134_950_000)
        ds4 = PathScore("DS4_verkko_all", _components(17, "ds4_"), 141_220_000, 141_220_000)
        self.assertEqual((ds1.gaps, ds4.gaps), (2, 16))

        for pool in ([ds1, ds4], [ds4, ds1]):
            self.assertIs(select(pool, ref_len), ds1)
            win, diag = guarded_select(pool, ref_len)
            self.assertIs(win, ds1)
            self.assertIsNone(diag["reverted"])

    def test_02_zs11_a01_gap_penalty_cap_rejects_large_collapse_without_cut(self):
        # 02_ZS11 A01 without HiFi cut: 1-gap 41.54 Mb (85.8%) vs 21-gap verkko 46.75 Mb (96.6%).
        # Coverage diff (+10.8-11.1%) exceeds MAX_GAP_PENALTY (5%), so the fragmented complete
        # assembly MUST win instead of silently dropping a 5 Mb internal collapse.
        ref_len = 47_000_000
        ds1 = PathScore("DS1", _components(2, "ds1_"), 41_540_000, 41_540_000)
        ds3 = PathScore("DS3_verkko", _components(22, "ds3_"), 46_750_000, 46_750_000)
        self.assertEqual((ds1.gaps, ds3.gaps), (1, 21))

        for pool in ([ds1, ds3], [ds3, ds1]):
            self.assertIs(select(pool, ref_len), ds3)
            win, diag = guarded_select(pool, ref_len)
            self.assertIs(win, ds3)
            self.assertIsNone(diag["reverted"])

    def test_genuinely_more_complete_multi_contig_assembly_still_wins(self):
        # 10 extra gaps buying +15% coverage (+1.5%/gap > 1%/gap) must still win.
        ref_len = 100_000_000
        incomplete = PathScore("incomplete", _components(1, "inc_"), 80_000_000, 80_000_000)
        complete = PathScore("complete", _components(11, "cmp_"), 95_000_000, 95_000_000)
        self.assertEqual((incomplete.gaps, complete.gaps), (0, 10))

        for pool in ([incomplete, complete], [complete, incomplete]):
            self.assertIs(select(pool, ref_len), complete)
            win, diag = guarded_select(pool, ref_len)
            self.assertIs(win, complete)
            self.assertIsNone(diag["reverted"])

    def test_exact_gap_scale_100_boundary_for_component_and_internal_gaps(self):
        # For ref_len = 100_000 and +3 gaps, threshold is 3 * 100_000 / 100 = 3_000 bp (3.0% > 1% band).
        ref_len = 100_000
        simple = PathScore("simple", ("a",), 90_000, 90_000)
        at_limit_components = PathScore("limit_comp", _components(4, "b_"), 93_000, 93_000)
        above_limit_components = PathScore("above_comp", _components(4, "c_"), 93_001, 93_001)
        at_limit_internal = PathScore("limit_int", ("d",), 93_000, 93_000, internal_gaps=3)
        above_limit_internal = PathScore("above_int", ("e",), 93_001, 93_001, internal_gaps=3)

        for tied_or_below in (at_limit_components, at_limit_internal):
            self.assertIs(select([simple, tied_or_below], ref_len), simple)
            self.assertIs(select([tied_or_below, simple], ref_len), simple)
        for strictly_above in (above_limit_components, above_limit_internal):
            self.assertIs(select([simple, strictly_above], ref_len), strictly_above)
            self.assertIs(select([strictly_above, simple], ref_len), strictly_above)

    def test_guarded_select_clean_gain_and_reversion_guards_under_gap_scale_100(self):
        ref_len = 100_000
        # Penalized 0-gap baseline: 100% raw oriented, 4% chimera penalty -> 96% effective.
        penalized = PathScore("penalized", ("p",), 100_000, 100_000, 0, 4_000, 4_000)

        # Clean replacement with 98% raw oriented (2pp loss, net_gain = 4000 - 2000 = 2000 = 2%):
        # - 1 extra gap: 100 * 2000 = 200_000 > 100_000 * 1 = 100_000 -> clean_gain=True -> accepted.
        clean_1gap = PathScore("clean_1gap", _components(2, "c1_"), 98_000, 98_000)
        win, diag = guarded_select([penalized, clean_1gap], ref_len)
        self.assertIs(win, clean_1gap)
        self.assertEqual((diag["unpenalized"], diag["penalized"], diag["reverted"]), ("penalized", "clean_1gap", None))

        # - 2 extra gaps: 100 * 2000 = 200_000 <= 100_000 * 2 = 200_000 -> under GAP_SCALE=100,
        #   penalized already disqualifies clean_2gaps inside select(adjusted), so penalized stays selected.
        clean_2gaps = PathScore("clean_2gaps", _components(3, "c2_"), 98_000, 98_000)
        win, diag = guarded_select([penalized, clean_2gaps], ref_len)
        self.assertIs(win, penalized)
        self.assertEqual((diag["unpenalized"], diag["penalized"], diag["reverted"]), ("penalized", "penalized", None))

        # - 2 extra gaps with +1 bp more net_gain (2001 bp): 100 * 2001 = 200_100 > 200_000 ->
        #   clean_2gaps_plus1 survives select(adjusted) and satisfies clean_gain -> accepted.
        clean_2gaps_plus1 = PathScore("clean_2gaps_plus1", _components(3, "c2p_"), 98_001, 98_001)
        win, diag = guarded_select([penalized, clean_2gaps_plus1], ref_len)
        self.assertIs(win, clean_2gaps_plus1)
        self.assertEqual(
            (diag["unpenalized"], diag["penalized"], diag["reverted"]),
            ("penalized", "clean_2gaps_plus1", None),
        )

        # Residual penalty on replacement disables clean_gain even when net_gain/gap > 1%.
        impure_1gap = PathScore("impure_1gap", _components(2, "imp_"), 98_000, 98_000, 0, 1, 1)
        win, diag = guarded_select([penalized, impure_1gap], ref_len)
        self.assertIs(win, penalized)
        self.assertEqual(diag["reverted"], "coverage_loss_gt_1pp_and_more_gaps")

        # Raw coverage loss > 5pp reverts regardless of clean_gain.
        heavily_penalized = PathScore("heavy", ("h",), 100_000, 100_000, 0, 20_000, 20_000)
        too_short = PathScore("too_short", _components(2, "ts_"), 94_999, 94_999)
        win, diag = guarded_select([heavily_penalized, too_short], ref_len)
        self.assertIs(win, heavily_penalized)
        self.assertEqual(diag["reverted"], "coverage_loss_gt_5pp")

        # Raw coverage loss <= 1pp with extra gaps is accepted without needing clean_gain.
        within_1pp = PathScore("within_1pp", _components(3, "w1_"), 99_000, 99_000, 0, 10, 10)
        win, diag = guarded_select([penalized, within_1pp], ref_len)
        self.assertIs(win, within_1pp)
        self.assertIsNone(diag["reverted"])


if __name__ == "__main__":
    unittest.main()
