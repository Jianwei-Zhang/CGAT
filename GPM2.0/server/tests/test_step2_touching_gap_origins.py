import unittest

from server.tools.lgz_core.repair_structural import (
    PRIMARY_OVERLAP_POLICY,
    apply_corrections,
)
from server.tools.lgz_core.stage_io import gap_objects
from server.tools.lgz_core.step2_engine import attach_gap_origins


class TouchingGapOriginsTests(unittest.TestCase):
    def test_apply_corrections_coalesces_touching_gap_origins_for_step2(self):
        # Two q1 gaps separated by an island removed by a structural correction
        # (leaving two adjacent 100-N segments that merge into a single 200-N run).
        left_seq = "A" * 500
        mid_seq = "C" * 300
        right_seq = "G" * 500
        n100 = "N" * 100
        sources = {
            ("DS1", "c1"): left_seq,
            ("DS1", "c2"): mid_seq,
            ("DS1", "c3"): right_seq,
        }
        path = [
            {
                "segment_kind": "source",
                "length": 500,
                "dataset_name": "DS1",
                "contig_name": "c1",
                "source_start": 1,
                "source_end": 500,
                "orientation": "+",
                "source_card_key": "k1",
                "evidence_ids": [],
            },
            {
                "segment_kind": "gap",
                "length": 100,
                "dataset_name": "",
                "contig_name": "",
                "source_start": None,
                "source_end": None,
                "orientation": "",
                "source_card_key": "",
                "evidence_ids": [],
            },
            {
                "segment_kind": "source",
                "length": 300,
                "dataset_name": "DS1",
                "contig_name": "c2",
                "source_start": 1,
                "source_end": 300,
                "orientation": "+",
                "source_card_key": "k2",
                "evidence_ids": [],
            },
            {
                "segment_kind": "gap",
                "length": 100,
                "dataset_name": "",
                "contig_name": "",
                "source_start": None,
                "source_end": None,
                "orientation": "",
                "source_card_key": "",
                "evidence_ids": [],
            },
            {
                "segment_kind": "source",
                "length": 500,
                "dataset_name": "DS1",
                "contig_name": "c3",
                "source_start": 1,
                "source_end": 500,
                "orientation": "+",
                "source_card_key": "k3",
                "evidence_ids": [],
            },
        ]
        q1_seq = left_seq + n100 + mid_seq + n100 + right_seq
        q1_gaps = gap_objects("C08", "q1", q1_seq)
        self.assertEqual(len(q1_gaps), 2)
        g1, g2 = q1_gaps
        # Accepted correction covers g1 (501..600) AND removes the entire intervening island (601..900),
        # emitting a normalized 100-N gap immediately abutting untouched g2 (901..1000).
        cand = {
            "outcome": "accepted",
            "candidate_id": "cand-touch-1",
            "chr": "C08",
            "object_id": g1["object_id"],
            "covered_object_ids": [g1["object_id"]],
            "input_start": 501,
            "input_end": 900,
            "junction_policy": "normalized_gap",
        }
        _, out_records, _, origins = apply_corrections(
            ["C08"], {"C08": path}, {"C08": q1_seq}, q1_gaps, [cand], sources
        )
        corrected_gaps = gap_objects("C08", "q1_corrected", out_records["C08"])
        self.assertEqual(len(corrected_gaps), 1)
        self.assertEqual(
            (corrected_gaps[0]["start0"], corrected_gaps[0]["end0"]),
            (500, 700),
        )
        # Must map cleanly without raising "cannot map corrected Step2 gap back to q1"
        attach_gap_origins(corrected_gaps, origins)
        self.assertEqual(corrected_gaps[0]["origin"]["object_id"], g1["object_id"])
        self.assertEqual(
            corrected_gaps[0]["origin"]["coalesced_object_ids"],
            [g2["object_id"]],
        )

    def test_apply_corrections_coalesces_touching_gaps_from_gapless_junction(self):
        left_seq = "A" * 500
        mid_seq = "C" * 200
        right_seq = "G" * 500
        n100 = "N" * 100
        sources = {
            ("DS1", "c1"): left_seq,
            ("DS1", "c2"): mid_seq,
            ("DS1", "c3"): right_seq,
        }
        path = [
            {
                "segment_kind": "source",
                "length": 500,
                "dataset_name": "DS1",
                "contig_name": "c1",
                "source_start": 1,
                "source_end": 500,
                "orientation": "+",
                "source_card_key": "k1",
                "evidence_ids": [],
            },
            {
                "segment_kind": "gap",
                "length": 100,
                "dataset_name": "",
                "contig_name": "",
                "source_start": None,
                "source_end": None,
                "orientation": "",
                "source_card_key": "",
                "evidence_ids": [],
            },
            {
                "segment_kind": "source",
                "length": 200,
                "dataset_name": "DS1",
                "contig_name": "c2",
                "source_start": 1,
                "source_end": 200,
                "orientation": "+",
                "source_card_key": "k2",
                "evidence_ids": [],
            },
            {
                "segment_kind": "gap",
                "length": 100,
                "dataset_name": "",
                "contig_name": "",
                "source_start": None,
                "source_end": None,
                "orientation": "",
                "source_card_key": "",
                "evidence_ids": [],
            },
            {
                "segment_kind": "source",
                "length": 500,
                "dataset_name": "DS1",
                "contig_name": "c3",
                "source_start": 1,
                "source_end": 500,
                "orientation": "+",
                "source_card_key": "k3",
                "evidence_ids": [],
            },
        ]
        q1_seq = left_seq + n100 + mid_seq + n100 + right_seq
        q1_gaps = gap_objects("C08", "q1", q1_seq)
        g1, g2 = q1_gaps
        # Gapless correction covers g1 and deletes mid_seq (leaving untouched g2 intact, no merge here;
        # instead test two normalized corrections that abut each other).
        cand1 = {
            "outcome": "accepted",
            "candidate_id": "cand-a",
            "chr": "C08",
            "object_id": g1["object_id"],
            "covered_object_ids": [g1["object_id"]],
            "input_start": 501,
            "input_end": 700,
            "junction_policy": "normalized_gap",
        }
        cand2 = {
            "outcome": "accepted",
            "candidate_id": "cand-b",
            "chr": "C08",
            "object_id": g2["object_id"],
            "covered_object_ids": [g2["object_id"]],
            "input_start": 701,
            "input_end": 900,
            "junction_policy": "normalized_gap",
        }
        _, out_records, _, origins = apply_corrections(
            ["C08"], {"C08": path}, {"C08": q1_seq}, q1_gaps, [cand1, cand2], sources
        )
        corrected_gaps = gap_objects("C08", "q1_corrected", out_records["C08"])
        self.assertEqual(len(corrected_gaps), 1)
        self.assertEqual((corrected_gaps[0]["start0"], corrected_gaps[0]["end0"]), (500, 700))
        attach_gap_origins(corrected_gaps, origins)
        self.assertEqual(corrected_gaps[0]["origin"]["object_id"], g1["object_id"])
        self.assertEqual(corrected_gaps[0]["origin"]["coalesced_object_ids"], [g2["object_id"]])


if __name__ == "__main__":
    unittest.main()
