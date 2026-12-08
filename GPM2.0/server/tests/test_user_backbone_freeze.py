import tempfile
import unittest
from pathlib import Path

from backbone_test_support import SERVER, job, launch, load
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

    def test_repair_consumers_require_the_step1_winner_backlink(self):
        import json, random, subprocess, sys
        from lgz_contract import ContractError, validate_contract
        from lgz_core.common import sha256_file, write_tsv

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rng = random.Random(42)
            left, right, other, fill = ("".join(rng.choices("ACGT", k=n)) for n in (16000, 16000, 4000, 1800))
            draft, donor, root = base / "draft.fa", base / "donor.fa", base / "job"
            draft.write_text(f">chr1\n{left}{'N'*1600}{right}\n>chr2\n{other}\n")
            donor.write_text(f">fill\n{left}{fill}{right}\n")
            launch(root, "-b", draft, "--ds", "ordinary", donor, "--skip-self", "-t", 1,
                   "--minimap-preset", "asm5", "-gt", "none", "-tt", "none")
            self.assertEqual(validate_contract(root, publication=True, runtime=True)["entry_mode"], "B")
            path = WorkspaceLayout.detect(root).path
            rel = "grt/evidence/step1/candidates.tsv"
            rows = read_tsv(path(rel))
            winner, = [r for r in rows if r["outcome"] == "accepted"]
            self.assertTrue(winner["event_id"])
            winner["event_id"] = ""
            write_tsv(path(rel), list(winner), rows)
            status = path("metadata/grt_stage_status.tsv")
            stages = read_tsv(status)
            row = next(r for r in stages if r["stage"] == "step1")
            cp = path(row["checkpoint_relpath"])
            data = load(cp)
            key, = [k for k in data["output_hashes"] if path(k) == path(rel)]
            data["output_hashes"][key] = sha256_file(path(rel))
            cp.write_text(json.dumps(data))
            row["checkpoint_sha256"] = sha256_file(cp)
            write_tsv(status, list(row), stages)
            with self.assertRaisesRegex(ContractError, "accepted candidate differs from emitting Step1 event"):
                validate_contract(root, publication=True, runtime=True)
            for stage in ("2", "3"):
                run = subprocess.run([sys.executable, SERVER / "tools/backbone_repair.py", "--stage", stage,
                                      "--server-dir", root], capture_output=True, text=True)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("accepted candidate differs from emitting Step1 event", run.stderr)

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

    def test_mode_b_wires_safe_donor_pool_stage0_guard_and_lazy_source_store(self):
        from lgz_core.donor_assignment_policy import LOCALITY_NAME
        from lgz_core.repair_structural import plan_dovetails
        from lgz_core.source_store import IndexedSourceCatalog, LazySequence
        from lgz_core.stage_io import source_catalog

        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp), mode="B", external=True)
            l = WorkspaceLayout.detect(root)
            freeze_cp = load(l.path("grt/checkpoints/donor_freeze.json"))
            fp_payload = freeze_cp.get("fingerprint_payload") or {}
            self.assertIn("assignment_policy", fp_payload)
            self.assertIn("locality_policy", fp_payload)
            self.assertIn("inputs", fp_payload)
            self.assertEqual(load(l.path("grt/evidence/step1/suppressed_overlap_intervals.json")), [])
            for stage in ("step1", "step2"):
                self.assertTrue(l.path(f"grt/evidence/{stage}/{LOCALITY_NAME}").is_file())
                pools = load(l.path(f"grt/evidence/{stage}/donor_pools.json"))
                self.assertIn("pools", pools)
                self.assertEqual(set(pools["pools"]), {"z2", "A1"})
            sources = source_catalog(root)
            try:
                self.assertIsInstance(sources, IndexedSourceCatalog)
                self.assertTrue(all(isinstance(seq, LazySequence) for seq in sources.values()))
                self.assertEqual(
                    plan_dovetails(root, None, "test-run", {}, {}, [], set(), sources, {}, None, stage="step1"),
                    ([], []),
                )
            finally:
                sources.close()
