import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backbone_refinement import admit, classify, has_gap
from backbone_test_support import job, load
from refinement_bundle_fixture import create
from refinement_bundle_validate import validate_payload


class Structural(unittest.TestCase):
    def test_join_short_masks_preserved(self):
        self.assertFalse(has_gap(io.BytesIO(b">not-a-gap\nA" + b"N" * 99 + b"A\n")))
        self.assertTrue(has_gap(io.BytesIO(b">q\nA" + b"N" * 99 + b"\nn\n")))
        gaps = [
            dict(gap_id="g", start=0, end=100),
            dict(gap_id="s", start=200, end=299),
        ]
        edits = [
            dict(
                edit_id="e1",
                tool="degap",
                chromosome="q",
                start=0,
                end=299,
                replacement=None,
                gap_ids=["g", "s"],
                native_job="fixture",
                evidence={"test": 1},
            )
        ]
        allow, accepted, reject = classify(dict(original_gaps=gaps, edits=edits))
        self.assertEqual(allow, {"g"})
        self.assertFalse(accepted)
        self.assertEqual(reject[0]["edit_id"], "e1")

    def test_four_controlled_publications_schema7(self):
        # Existing fixture supplies a sealed native proposal; exercise the new admission
        # before constructing genuine Full/Light derivatives. No native refiner launched.
        from refinement_reports import build_tool_report as report

        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp))
            for tool in ("degap", "tgsgapcloser", "quartet", "lrgapcloser"):

                def gate(root, result):
                    admit(root, result)
                    return report(root, result)

                with (
                    self.subTest(tool=tool),
                    patch(
                        "refinement_bundle_fixture.build_tool_report", side_effect=gate
                    ),
                ):
                    result, full, light = create(
                        root,
                        tool=tool,
                        reuse_workspace=True,
                        sequence="ACGT",
                        project_delivery=True,
                    )
                    self.assertEqual(result["provenance"]["counts"]["closed"], 1)
                    for view in (light, full):
                        app = load(view / "metadata/grt_app_manifest.json")
                        self.assertEqual(app["schema_version"], "7")
                        self.assertEqual(app["reference_mode"], "self_backbone")
                        validate_payload(view)

    def test_short_mask_proposal_publishes_zero_changed_current_parent(self):
        from backbone_test_support import inputs, launch
        from refinement_reports import build_tool_report as report
        from telomere_baseline import choose
        from lgz_core.common import read_fasta

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            draft, _, _, reads = inputs(base)
            root = base / "job"
            # First raw N-run is a mask, second a structural gap. The controlled
            # native fixture edits only the first, so nothing can be published as closed.
            draft.write_text(
                draft.read_text().replace("chromosome two\n", "chromosome two\nACnnTG")
            )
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
                "-t",
                "1",
                "--skip-self",
                "--minimap-preset",
                "asm5",
            )

            def gate(root, result):
                admit(root, result)
                return report(root, result)

            with patch("refinement_bundle_fixture.build_tool_report", side_effect=gate):
                result, full, light = create(
                    root,
                    tool="degap",
                    reuse_workspace=True,
                    sequence="ACGT",
                    project_delivery=True,
                )
            p = result["provenance"]
            self.assertEqual(
                (p["status"], p["accepted_edit_count"], p["original_gap_count"]),
                ("completed_zero_accepted", 0, 1),
            )
            self.assertEqual(
                read_fasta(draft), read_fasta(Path(result["staging"]) / "assembly.fa")
            )
            self.assertEqual(
                choose(
                    "auto",
                    {
                        "status": "completed",
                        "tools": {"degap": {"status": "published"}},
                    },
                    {"degap": {"closed": 0, "accepted_edits": 0}},
                ),
                "degap",
            )
            self.assertTrue(validate_payload(light))
