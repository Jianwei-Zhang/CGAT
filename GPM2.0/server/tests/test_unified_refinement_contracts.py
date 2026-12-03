"""Slice 1 executable contract tests: policy v2, canonical UTF-8 JSON, and fail-closed fixtures."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from refinement_policy import (
    DEFAULT_POLICY_ID,
    LEGACY_POLICY_ID,
    PolicyError,
    canonical_sha256,
    canonical_tool,
    canonical_utf8_json,
    generation_id,
    load_policy,
    policy_order,
    select_winner,
    validate_tool_list,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures/unified_refinement"


class SharedPolicyContractTests(unittest.TestCase):
    def test_contract_orders_and_aliases(self):
        policy = load_policy()
        self.assertEqual(policy["default_policy_id"], DEFAULT_POLICY_ID)
        self.assertEqual(
            policy_order("gap", DEFAULT_POLICY_ID),
            ("degap", "tgsgapcloser", "quartet", "lrgapcloser"),
        )
        self.assertEqual(
            policy_order("tel", DEFAULT_POLICY_ID),
            ("degap", "teloclip", "telocomp"),
        )
        self.assertEqual(
            policy_order("gap", LEGACY_POLICY_ID),
            ("degap", "lrgapcloser", "tgsgapcloser", "quartet"),
        )
        self.assertEqual(policy_order("tel", LEGACY_POLICY_ID), ("degap",))
        self.assertEqual(canonical_tool("tel", "telseeker"), "degap")
        self.assertEqual(canonical_tool("tel", "degap"), "degap")
        self.assertEqual(canonical_tool("gap", "degap"), "degap")

    def test_canonical_generation_vectors_including_non_ascii(self):
        data = json.loads((FIXTURES / "canonical_generation_vectors.json").read_text(encoding="utf-8"))
        uni = data["unicode_canonical"]
        encoded = canonical_utf8_json(uni["input"])
        self.assertEqual(encoded.decode("utf-8"), uni["canonical_utf8"])
        self.assertIn("染色体.1.α", uni["canonical_utf8"])
        self.assertEqual(canonical_sha256(uni["input"]), uni["sha256"])

        for case in data["auto_descriptors"]:
            with self.subTest(case=case["name"]):
                raw = canonical_utf8_json(case["descriptor"])
                self.assertEqual(len(raw), case["canonical_len_bytes"])
                self.assertEqual(generation_id(case["descriptor"]), case["generation"])

        for case in data["priority_elections"]:
            with self.subTest(election=case["name"]):
                winner = select_winner(
                    case["family"],
                    case["candidates"],
                    policy_id=case["policy_id"],
                )
                self.assertEqual(winner, case["expected_winner"])

    def test_fail_closed_invalid_fixtures(self):
        data = json.loads((FIXTURES / "invalid_fixtures.json").read_text(encoding="utf-8"))
        for case in data["cases"]:
            with self.subTest(invalid=case["name"]):
                kind = case["kind"]
                if kind == "policy_order":
                    with self.assertRaises(PolicyError):
                        policy_order(case["family"], case["policy_id"])
                elif kind == "validate_tool_list":
                    with self.assertRaises(PolicyError):
                        validate_tool_list(
                            case["family"],
                            case["tools"],
                            case.get("policy_id", DEFAULT_POLICY_ID),
                            allow_alias=case.get("allow_alias", False),
                        )
                elif kind == "canonical_json":
                    with self.assertRaises(PolicyError):
                        canonical_utf8_json(case["value"])
                elif kind == "generation_id":
                    with self.assertRaises(PolicyError):
                        generation_id(case["descriptor"])
                elif kind == "select_winner":
                    with self.assertRaises(PolicyError):
                        select_winner(case["family"], case["candidates"])
                else:
                    self.fail(f"unhandled invalid fixture kind: {kind}")

    def test_manual_v3_valid_fixture_structure(self):
        fixture = json.loads((FIXTURES / "manual_v3_valid_fixture.json").read_text(encoding="utf-8"))
        tasks = fixture["tasks"]
        results = fixture["results"]
        self.assertEqual(tasks["schema"], "cgat.app-refinement-tasks.v3")
        self.assertEqual(results["schema"], "cgat.app-refinement-results.v3")
        self.assertEqual(tasks["policy_id"], DEFAULT_POLICY_ID)
        expected_pairs = {(l["id"], t) for l in tasks["loci"] for t in l["tools"]}
        actual_pairs = {(r["locus_id"], r["tool"]) for r in results["results"]}
        self.assertEqual(actual_pairs, expected_pairs)
        self.assertEqual(len(results["results"]), len(expected_pairs))


if __name__ == "__main__":
    unittest.main()
