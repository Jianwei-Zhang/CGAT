import os
import tempfile
import unittest
from pathlib import Path

import post_lgz_degap as binding
from refinement_reads import file_identity
from refinement_scratch import identity


class RefinementBindingTests(unittest.TestCase):
    def test_hardlink_keeps_binding_but_replacement_and_mtime_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'q3.fa'
            path.write_bytes(b'AAAA')
            before = binding.stat_key(path)
            prepared, scratch = file_identity(path), identity(path.stat())
            os.link(path, path.with_suffix('.archive'))
            self.assertEqual(file_identity(path), prepared)
            self.assertEqual(identity(path.stat()), scratch)
            self.assertEqual(binding.stat_key(path), before)
            os.utime(path, ns=(before[3], before[3] + 2_000_000_000))
            self.assertNotEqual(binding.stat_key(path), before)
            replacement = path.with_suffix('.new')
            replacement.write_bytes(b'TTTT')
            os.utime(replacement, ns=(before[3], before[3]))
            replacement.replace(path)
            self.assertNotEqual(binding.stat_key(path), before)
