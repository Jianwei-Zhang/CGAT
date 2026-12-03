import hashlib
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from backbone_test_support import job


class Delivery(unittest.TestCase):
    def test_external_full_light_axis_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp), mode="B", external=True)
            gens = []
            for mode in ("full", "light"):
                with tarfile.open(root / f"07_delivery/job.{mode}.tar.gz") as archive:

                    def read(rel):
                        return archive.extractfile("job/" + rel).read()

                    app = json.loads(read("metadata/grt_app_manifest.json"))
                    self.assertEqual(app["schema_version"], "6")
                    self.assertEqual(app["reference_mode"], "external")
                    gens.append(app["project_delivery"]["generation"])
                    for field in ("backbone_entry", "backbone_comparison"):
                        doc = read(app[field]["relpath"])
                        self.assertEqual(
                            hashlib.sha256(doc).hexdigest(), app[field]["sha256"]
                        )
                    comp = json.loads(doc)
                    self.assertEqual(comp["target_records"][0]["id"], "different_name")
                    self.assertIn(
                        "Initial_user_backbone", read("metadata/reference.tsv").decode()
                    )
                    self.assertEqual(
                        json.loads(read("metadata/backbone_entry.json"))[
                            "target_order"
                        ],
                        ["z2", "A1"],
                    )
                    self.assertEqual(
                        any(m.name.endswith(".fa") for m in archive), mode == "full"
                    )
                    self.assertFalse(any(".runtime/" in m.name for m in archive))
            self.assertEqual(*gens)
