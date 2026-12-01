import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import post_lgz_degap as binding


class RefinementBindingTests(unittest.TestCase):
    def test_hardlink_and_same_length_overwrite_with_restored_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'q3.fa'
            path.write_bytes(b'AAAA')
            before, sha = binding.stat_key(path), binding.digest(path)
            with patch.object(binding, 'digest', side_effect=AssertionError):
                self.assertTrue(binding.matches_binding(path, before, sha))
            os.link(path, path.with_suffix('.archive'))
            self.assertNotEqual(binding.stat_key(path), before)
            self.assertTrue(binding.matches_binding(path, before, sha))
            self.assertFalse(binding.matches_binding(path, before, None))
            path.write_bytes(b'TTTT')
            os.utime(path, ns=(before[3], before[3]))
            self.assertFalse(binding.matches_binding(path, before, sha))
