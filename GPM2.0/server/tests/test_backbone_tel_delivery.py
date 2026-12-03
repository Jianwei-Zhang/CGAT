import tempfile
import unittest
from pathlib import Path

from backbone_test_support import job, load
from telomere_delivery import verify


class TelDelivery(unittest.TestCase):
    def test_zero_structural_gaps_go_to_real_census_not_native_gap_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp), gap=99, gt="all", tt="all")
            batch = load(next((root / ".runtime/refinement/batches").glob("*.json")))
            self.assertEqual(batch["status"], "no_remaining_gaps")
            self.assertEqual(len(batch["tools"]), 4)
            self.assertTrue(
                all(not t["native_executed"] for t in batch["tools"].values())
            )
            zipfile = next((root / "07_delivery").glob("*.telomere.*.zip"))
            self.assertTrue(verify(zipfile))
            self.assertTrue((root / "07_delivery/job.light.tar.gz").is_file())

    def test_three_unchanged_tool_proposals_share_current_parent(self):
        from unittest.mock import patch

        from backbone_test_support import inputs, launch
        from run_all_runner import WorkspaceLock
        from telomere_batch import run
        from telomere_config import save
        from workspace_layout import WorkspaceLayout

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
            bundle = verify(next((root / "07_delivery").glob("*.telomere.*.zip")))
            self.assertEqual(len(bundle["variants"]), 3)
            self.assertEqual(bundle["parent"]["reference_mode"], "self_backbone")
