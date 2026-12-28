import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from backbone_test_support import inputs, launch, load
from project_auto_patch import INDEX as PATCH_INDEX
from project_delivery import INDEX as PROJECT_INDEX
from telomere_catalog import current as current_tel
from workspace_layout import WorkspaceLayout


class TelDelivery(unittest.TestCase):
    def test_zero_structural_gaps_go_to_real_census_not_native_gap_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft, _, _, reads = inputs(Path(tmp), gap=99)
            root = Path(tmp) / "job"
            launch(root, "-b", draft, "--skip-self", "-t", "4", "--minimap-preset", "asm5",
                   "-gt", "all", "-tt", "all", "--hifi", reads)
            self.assertEqual(current_tel(WorkspaceLayout.detect(root))["parent"]["parent_id"], "lgz")
            batch = load(next((root / ".runtime/refinement/batches").glob("*.json")))
            self.assertEqual(batch["status"], "no_remaining_gaps")
            self.assertEqual(len(batch["tools"]), 4)
            self.assertTrue(
                all(not t["native_executed"] for t in batch["tools"].values())
            )
            # Lead Decision 1: new public *.telomere.*.zip is retired; unified v2 auto patch + Full/Light carry Tel.
            self.assertEqual(list((root / "07_delivery").glob("*.telomere.*.zip")), [])
            auto_patch = root / "07_delivery/job.auto.patch.zip"
            self.assertTrue(auto_patch.is_file())
            with zipfile.ZipFile(auto_patch) as z:
                idx = json.loads(z.read(PATCH_INDEX).decode("utf-8"))
            self.assertEqual(idx["schema_version"], 2)
            self.assertEqual(idx["descriptor"]["policy_id"], "locus-priority-v2")
            self.assertEqual(idx["descriptor"]["gap_variants"], {})
            self.assertIsNotNone(idx["descriptor"]["attempts"]["tel"]["batch_id"])
            with tarfile.open(root / "07_delivery/job.light.tar.gz") as arc:
                proj = json.loads(arc.extractfile("job/" + PROJECT_INDEX).read().decode("utf-8"))
            self.assertEqual(proj["schema_version"], 2)
            self.assertEqual(proj["generation"], idx["generation"])

    def test_three_unchanged_tool_proposals_share_current_parent(self):
        from unittest.mock import patch

        from run_all_runner import WorkspaceLock
        from telomere_batch import run
        from telomere_config import save

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            draft, _, _, reads = inputs(folder, gap=0)
            draft.write_text(
                draft.read_text().replace(
                    ">z2 chromosome two\n", ">z2\n" + "TTTAGGG" * 120
                )
            )
            root = folder / "job"
            launch(
                root,
                "-b",
                draft,
                "--hifi",
                reads,
                "-gt",
                "none",
                "-tt",
                "none",
                "--tel",
                "TTTAGGG",
                "5",
                "--skip-self",
                "-t",
                "1",
                "--minimap-preset",
                "asm5",
            )
            layout = WorkspaceLayout.detect(root)
            lock = WorkspaceLock(root, "controlled")
            lock.acquire()
            try:
                req = save(
                    root,
                    {"--telomere-tools": [["all"]], "--baseline": [["lgz"]]},
                    "controlled",
                    {"hifi": [str(reads)], "ont": []},
                    standalone=True,
                )

                def no_extension(tool, layout, job, parent, census, groups, threads):
                    return (
                        parent.path,
                        "no_candidates",
                        {},
                        {"fixture": "unchanged, no native executed"},
                    )

                with patch(
                    "telomere_batch.execute", side_effect=no_extension
                ) as adapter:
                    self.assertEqual(run(layout, lock, req, 1, integrated=False), 0)
                    self.assertEqual(adapter.call_count, 3)
            finally:
                lock.release()
            self.assertEqual(list((root / "07_delivery").glob("*.telomere.*.zip")), [])
            proof = current_tel(layout)
            self.assertEqual(proof["schema"], "cgat.telomere-batch.v2")
            self.assertIsNone(proof["collection"])
            self.assertEqual(len(proof["immutable_variants"]), 3)
            self.assertEqual(proof["parent"]["reference_mode"], "self_backbone")
            auto_patch = root / "07_delivery/job.auto.patch.zip"
            self.assertTrue(auto_patch.is_file())
            with zipfile.ZipFile(auto_patch) as z:
                idx = json.loads(z.read(PATCH_INDEX).decode("utf-8"))
            self.assertEqual(idx["schema_version"], 2)
            self.assertEqual(len(idx["descriptor"]["tel_versions"]), 3)
            self.assertEqual(idx["descriptor"]["origin"]["reference_mode"], "self_backbone")
            self.assertEqual(set(idx["descriptor"]["active_versions"]), {"tel:degap", "tel:teloclip", "tel:telocomp"})
