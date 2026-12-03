import tempfile
import unittest
from pathlib import Path

from backbone_test_support import job, load
from lgz_core.common import read_tsv
from user_backbone_proof import validate_freeze
from workspace_layout import WorkspaceLayout


class Freeze(unittest.TestCase):
    def test_only_explicit_donors_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp), mode="B", external=True)
            l = WorkspaceLayout.detect(root)
            validate_freeze(root)
            self.assertEqual(
                {
                    r["dataset_name"]
                    for r in read_tsv(l.path("metadata/grt_donor_members.tsv"))
                },
                {"ordinary"},
            )
            self.assertEqual(
                load(l.path("metadata/backbone_entry.json"))["target_order"],
                ["z2", "A1"],
            )
            self.assertTrue(l.path("runs/ordinary_vs_ref/result.paf").stat().st_size)
            path = l.path("grt/q/q0.fa")
            path.write_bytes(path.read_bytes().replace(b"A", b"G", 1))
            with self.assertRaisesRegex(ValueError, "Frozen backbone artifact"):
                validate_freeze(root)

    def test_self_backbone_donor_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp), mode="B")
            l = WorkspaceLayout.detect(root)
            self.assertEqual(
                load(l.path("metadata/backbone_entry.json"))["reference_mode"],
                "self_backbone",
            )
            self.assertEqual(
                [r["stage"] for r in read_tsv(l.path("metadata/grt_stage_status.tsv"))],
                ["donor_freeze", "step1", "step2", "step3", "finalize"],
            )
