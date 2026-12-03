import tempfile
import unittest
from pathlib import Path

from backbone_test_support import inputs, launch
from server_run import RunnerError, parse_options


class Entry(unittest.TestCase):
    def test_public_surface(self):
        cwd = Path.cwd()
        self.assertEqual(
            parse_options(["-b", "draft.fa"], cwd),
            parse_options(["--backbone", "draft.fa"], cwd),
        )
        for flag in (
            "--backbone-chrs",
            "--backbone-min-len",
            "--use-unplaced-lgz",
            "--q0-breakpoints",
            "-r",
            "--resume",
        ):
            with self.subTest(flag=flag), self.assertRaises(RunnerError):
                parse_options([flag, "x"], cwd)
        with self.assertRaises(RunnerError):
            parse_options(["-b", "x", "--backbone", "y"], cwd)

    def test_no_reads_no_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            draft, _, ref, _ = inputs(base)
            root = base / "out"
            result = launch(root, "--ref", ref, "-b", draft, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--hifi and/or --ont", result.stdout)
            self.assertFalse(root.exists())
