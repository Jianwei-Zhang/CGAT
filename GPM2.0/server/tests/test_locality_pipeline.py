"""End-to-end LGZ Step1-3 + publication contract under pinned locality policies (real MUMmer4/minimap2, tiny)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.tests import test_source_structural_pipeline as structural
from server.tests.test_q0_publication import run_prepare, PROJECT
from server.tools.lgz_core.common import read_fasta, read_tsv

PINS = {"donor_policy": "donor_locus_policy_v2", "donor_scope_policy": "safe_donor_pool_v2",
        "chr_assignment_policy": "v2"}


class LocalityPipelineTests(unittest.TestCase):
    setUpClass = classmethod(structural.RealSourceStructuralPipelineTests.setUpClass.__func__)

    def workspace(self, directory, pins=None):
        root, *_ = structural.overlap_workspace(directory, tail_bp=1_050_000)
        (root / "metadata/reference_chr_locator.tsv").write_text(
            "reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\n")
        (root / "metadata/source_seq_n_regions.tsv").write_text("dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n")
        (root / "metadata/track_member_orders.tsv").write_text(
            "target_track\ttarget_chr\tmember_dataset\tmember_ctg\tmember_order\n"
            "backbone\tchr1\tbackbone\tleft\t1\nbackbone\tchr1\tbackbone\tright\t2\n")
        if pins:
            options = root / "metadata/prepare_options.tsv"
            options.write_text(options.read_text() + "".join(f"{k}\t{v}\n" for k, v in pins.items()))
        prepared = run_prepare(root)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        return root

    def run_all(self, root, env=None):
        for script in ("lgz_step1.py", "lgz_step2.py", "lgz_step3.py", "lgz_evidence_package.py"):
            cmd = [sys.executable, str(PROJECT / "server/tools" / script), "--server-dir", str(root), "--threads", "1"]
            if script != "lgz_evidence_package.py":
                for name, executable in self.tools.items():
                    cmd.extend(["--" + name, executable])
            proc = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, **(env or {})})
            self.assertEqual(proc.returncode, 0, f"{script}: {proc.stdout}\n{proc.stderr}")
        return dict(read_fasta(root / "grt/q/q3.fa"))

    def checkpoint(self, root, stage):
        return json.loads((root / f"grt/checkpoints/{stage}.json").read_bytes())

    def validate(self, root):
        from server.tools.lgz_core.contract.validator import validate_contract

        for strict in ("0", "1"):
            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": strict}):
                validate_contract(root, publication=True)

    def test_pinned_v2_pipeline_publishes_and_detects_snapshot_tamper(self):
        from server.tools.lgz_core.contract.errors import ContractError
        from server.tools.lgz_core.contract.validator import validate_contract

        with tempfile.TemporaryDirectory() as directory:
            v1 = self.run_all(self.workspace(Path(directory) / "v1"))
            root = self.workspace(Path(directory) / "v2", PINS)
            q3 = self.run_all(root)
            self.assertEqual(q3, v1)  # same accepted repair on this fixture
            freeze = self.checkpoint(root, "donor_freeze")["fingerprint_payload"]
            self.assertEqual(freeze["assignment_policy"]["policy"], "donor_locus_policy_v2")
            self.assertEqual(freeze["locality_policy"], PINS)
            snapshots = {stage: (root / f"grt/evidence/{stage}/reference_locality.json").read_bytes()
                         for stage in ("step1", "step2", "step3")}
            self.assertEqual(len(set(snapshots.values())), 1)
            for stage in ("step1", "step2", "step3"):
                identity = self.checkpoint(root, stage)["fingerprint_payload"]["reference_locality"]
                self.assertEqual(identity["donor_policy"], "donor_locus_policy_v2")
                self.assertEqual(identity["donor_scope"], "safe_donor_pool_v2")
            pools = json.loads((root / "grt/evidence/step1/donor_pools.json").read_bytes())
            self.assertEqual(pools["policy"], "safe_donor_pool_v2")
            self.assertIn("chr1", pools["pools"])
            for wrapper in (root / "grt/evidence/step1/mummer/by_chr").iterdir():
                payload = json.loads((wrapper / "cache.json").read_text())["fingerprint_payload"]
                self.assertEqual(payload["donor_scope"]["policy"], "safe_donor_pool_v2")
            audit = [row for stage in ("step1", "step2", "step3")
                     for row in json.loads((root / f"grt/evidence/{stage}/assignment_decisions.json").read_bytes())]
            self.assertTrue(audit)
            self.assertTrue(all("locality" in row["assignment_decision"] for row in audit))
            self.validate(root)
            # A missing or altered v2 snapshot is an integrity error, never a silent v1 fallback.
            path = root / "grt/evidence/step2/reference_locality.json"
            original = path.read_bytes()
            path.write_bytes(original.replace(b'"unaligned"', b'"unique_single_arm"', 1))
            with self.assertRaises(ContractError):
                validate_contract(root, publication=True)
            path.unlink()
            with self.assertRaises(ContractError):
                validate_contract(root, publication=True)
            path.write_bytes(original)
            validate_contract(root, publication=True)

    def test_global_scope_opt_out_and_stage0_disabled_compatibility(self):
        with tempfile.TemporaryDirectory() as directory:
            scoped = self.run_all(self.workspace(Path(directory) / "scoped", PINS))
            root = self.workspace(Path(directory) / "global", PINS)
            env = {"GPM_LGZ_DONOR_POOL_SCOPE": "global", "GPM_LGZ_STAGE0_DOVETAIL": "0"}
            self.assertEqual(self.run_all(root, env), scoped)
            self.assertFalse((root / "grt/evidence/step1/donor_pools.json").exists())
            self.assertEqual(self.checkpoint(root, "step1")["fingerprint_payload"]["reference_locality"]["donor_scope"],
                             "global")
            for wrapper in (root / "grt/evidence/step1/mummer/by_chr").iterdir():
                self.assertNotIn("donor_scope", json.loads((wrapper / "cache.json").read_text())["fingerprint_payload"])
            with patch.dict(os.environ, env):
                self.validate(root)

    def test_unpinned_workspace_stays_v1(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.workspace(Path(directory) / "legacy")
            self.run_all(root)
            freeze = self.checkpoint(root, "donor_freeze")["fingerprint_payload"]
            self.assertNotIn("locality_policy", freeze)
            self.assertEqual(set(freeze["assignment_policy"]), {"policy", "snapshot_sha256", "axes"})
            self.assertEqual(freeze["assignment_policy"]["policy"], "donor_assignment_policy_v1")
            for stage in ("step1", "step2", "step3"):
                self.assertNotIn("reference_locality", self.checkpoint(root, stage)["fingerprint_payload"])
                self.assertFalse((root / f"grt/evidence/{stage}/reference_locality.json").exists())
            for wrapper in (root / "grt/evidence/step1/mummer/by_chr").iterdir():
                self.assertNotIn("donor_scope", json.loads((wrapper / "cache.json").read_text())["fingerprint_payload"])
            audit = [row for stage in ("step1", "step2", "step3")
                     for row in json.loads((root / f"grt/evidence/{stage}/assignment_decisions.json").read_bytes())]
            self.assertTrue(audit)
            self.assertTrue(all("locality" not in row["assignment_decision"] for row in audit))
            self.validate(root)


if __name__ == "__main__":
    unittest.main()
