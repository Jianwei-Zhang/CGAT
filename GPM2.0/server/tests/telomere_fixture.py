import sys
import unittest
import tempfile
from pathlib import Path
from contextlib import ExitStack

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from telomere_path import Genome
from workspace_layout import initialize_workspace
from run_all_runner import WorkspaceLock

RULES = [dict(motif="TTAGGG", chromosome_min_repeat=3, rule_id="animal")]
TRACT = b"TTAGGG" * 4
BODY = b"aCgt" + b"C" * 4092 + b"tGaC"
SUPPORT = dict(support_tier="single_molecule_best", bindings=[dict(original_id="m0", input_sha256="1" * 64)])


class Case(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.layout = initialize_workspace(self.dir / "job", job_outputs=True, project_delivery=True)
        self.lock = WorkspaceLock(self.layout.root, "test-owner")
        self.lock.acquire()
        self.addCleanup(self.lock.release)

    def genome(self, name, seq):
        path = self.dir / name
        path.write_bytes(b">chr source header\n" + seq + b"\n")
        return self.stack.enter_context(Genome(path, self.dir))
