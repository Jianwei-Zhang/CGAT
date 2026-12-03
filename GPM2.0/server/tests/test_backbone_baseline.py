import os
import tempfile
import unittest
from pathlib import Path

from backbone_test_support import job, launch
from lgz_core.common import read_tsv
from user_backbone_proof import validate
from workspace_layout import WorkspaceLayout


class Direct(unittest.TestCase):
    def test_handoff_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = job(base, external=True)
            l = WorkspaceLayout.detect(root)
            units = [r["unit_id"] for r in read_tsv(l.path(".run_all/plan.tsv"))]
            self.assertIn("backbone_baseline", units)
            self.assertFalse(set(units) & {"grt_step1", "grt_step2", "grt_step3"})
            self.assertFalse(l.path("grt/q/q2.fa").exists())
            self.assertEqual(
                l.path("grt/q/q0.fa").read_bytes(), l.path("grt/q/q3.fa").read_bytes()
            )
            self.assertFalse(l.path("metadata/grt_events.jsonl").read_bytes())
            self.assertEqual(
                len(read_tsv(l.path("grt/evidence/step3/terminal_status.tsv"))), 4
            )
            self.assertEqual(validate(root)["entry_mode"], "C")
            launch(root, "-gt", "none", "-tt", "none")
            draft = base / "draft.fa"
            stamp = draft.stat()
            draft.write_bytes(draft.read_bytes().replace(b"T", b"G", 1))
            os.utime(draft, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertNotEqual(launch(root, "-b", draft, check=False).returncode, 0)
            l.path("grt/evidence/step3/terminal_status.tsv").write_text("")
            self.assertRaises(ValueError, validate, root)
