"""Byte fences from c510a66c; never regenerate these to accommodate B/C."""

import hashlib
import json
import unittest
from pathlib import Path

from lgz_core.q0_publication import publication_identity
from lgz_core.repair_common import ENGINE_SHA256
from refinement_native import ADAPTER_FILES


class LegacyIdentity(unittest.TestCase):
    def test_legacy_science(self):
        self.assertEqual(
            publication_identity(), "q0-publication-7fdb28b7b82cc37788163793"
        )
        self.assertEqual(
            ENGINE_SHA256,
            "87fb04fefc709c736737efadfca61b77219cd61e488b6fe75436ed05e3a6514b",
        )
        hashes = json.loads(
            Path(__file__).with_name("backbone_mode_a_golden.json").read_bytes()
        )
        self.assertTrue(set(ADAPTER_FILES) <= hashes.keys())
        for name, expected in hashes.items():
            path = Path(__file__).resolve().parents[1] / "tools" / name
            self.assertEqual(
                hashlib.sha256(path.read_bytes()).hexdigest(), expected, name
            )
