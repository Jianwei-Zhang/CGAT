"""Persisted Mode A producer IDs must survive implementation-only edits."""

import json
import unittest
from pathlib import Path

from lgz_core.q0_publication import publication_identity
from lgz_core.repair_common import ENGINE_SHA256


class LegacyIdentity(unittest.TestCase):
    def test_legacy_science(self):
        self.assertEqual(
            publication_identity(), "q0-publication-72f300e290c1dca333e78e4a"
        )
        hashes = json.loads(
            Path(__file__).with_name("backbone_mode_a_golden.json").read_bytes()
        )
        self.assertEqual(ENGINE_SHA256, hashes.pop("ENGINE_SHA256"))
