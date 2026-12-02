"""A sealed bridge still has to reconstruct the original LGZ exterior."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from server.tools.refinement_admission import degap_family_proposal
from server.tools.refinement_native_checkpoint import binding
from server.tools.refinement_sources import FastaCatalog, unused_bridge_pool
from server.tools.refinement_path import Gap
from test_refinement_admission import Genome


class RefinementBridgeTests(unittest.TestCase):
    def test_unused_sources_content_identity_and_no_pool_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = FastaCatalog(root, root / "indexes")
            base = {
                "chromosomes": [
                    {
                        "segments": [
                            {
                                "kind": "source",
                                "source": {"dataset": "A", "contig": "dup"},
                            }
                        ]
                    }
                ]
            }
            for ds, seq in [("A", "ACGTTT"), ("B", "GGTTAA")]:
                f = root / (ds + ".fa")
                f.write_text(">dup\n" + seq + "\n")
                catalog.register(ds, "dup", f, origin="lgz")
                if ds == "A":
                    self.assertIsNone(unused_bridge_pool(catalog, base, root / "cache"))
            pool = unused_bridge_pool(catalog, base, root / "cache")
            self.assertEqual(pool, unused_bridge_pool(catalog, base, root / "cache"))
            self.assertEqual(list(pool["members"].values())[0]["dataset"], "B")
            self.assertTrue(Path(pool["path"]).read_text().endswith("\nGGTTAA\n"))
            from server.tools.refinement_degap import verify_external_bridge

            source = dict(
                id=next(iter(pool["members"])),
                start=0,
                end=4,
                strand="-",
                sha256=hashlib.sha256(b"AACC").hexdigest(),
            )
            patch = SimpleNamespace(records={"p": (4,)}, blocks=lambda *_: [b"AACC"])
            self.assertEqual(
                verify_external_bridge(source, pool, catalog, patch),
                {
                    "dataset": "B",
                    "contig": "dup",
                    "start": 1,
                    "end": 4,
                    "orientation": "-",
                },
            )
            with self.assertRaisesRegex(ValueError, "differs from native integration"):
                verify_external_bridge(
                    source,
                    pool,
                    catalog,
                    SimpleNamespace(records={"p": (4,)}, blocks=lambda *_: [b"AAAA"]),
                )
            inv = SimpleNamespace(
                command=["degap"],
                tool="degap",
                recipe={"threads": 1},
                environment={},
                required_outputs=[],
                cwd=root,
            )
            paths = {x: root / x for x in ("01_inputs", "02_jobs", "03_native")}
            recipe = dict(
                runtime_sha256="runtime",
                reads=[],
                baseline_sha256="base",
                baseline_source_files=[],
                baseline_final_path_sha256="path",
            )
            a = binding(inv, recipe, paths, {})
            self.assertNotIn("bridge_pool", a)
            b = binding(
                inv,
                {**recipe, "bridge_pool": pool},
                paths,
                {pool["path"]: pool["sha256"]},
            )
            self.assertNotEqual(a, b)
            self.assertEqual(b["bridge_pool"]["sha256"], pool["sha256"])
            other = dict(pool, members={})
            self.assertNotEqual(
                b["bridge_pool"],
                binding(
                    inv,
                    {**recipe, "bridge_pool": other},
                    paths,
                    {pool["path"]: pool["sha256"]},
                )["bridge_pool"],
            )

    def test_sealed_bridge_evidence_does_not_override_real_boundary(self):
        j = dict(
            policy=dict(version="v"),
            mode="gap",
            gap_length=2,
            overlap_trim=0,
            left_replace_bases=0,
            right_replace_bases=0,
            flank_length_delta=0,
        )
        bridge = dict(
            bridge_method="spanning_read_single",
            support_reads=1,
            confidence_tier="single_strong_anchor",
        )
        row = dict(
            filled=True,
            chromosome="c",
            gap_start=5,
            gap_end=6,
            gap_len=2,
            left_flank_len=4,
            right_flank_len=4,
            replace_start=4,
            replace_end=5,
            replace_len=2,
            junction=j,
            bridge=bridge,
        )

        def admit(s):
            return degap_family_proposal(
                row,
                Genome("c", "AAAANNCCCC"),
                Genome("patch", "TT"),
                Genome("full", s),
                [Gap("g", "c", 4, 6)],
                source_dataset="native",
                native_job="job",
                artifact_sha256="sha",
                junction_policy="v",
                max_flank_replacement_bp=0,
            )

        edit, _ = admit("AAAATTCCCC")
        self.assertEqual(edit.evidence["bridge"], bridge)
        self.assertIsNone(admit("CAAATTCCCC")[0])

    def test_native_round_zero_to_cgat_publication(self):
        """Use real native tools; substitute only the installer receipt in the test environment."""
        import json
        import random
        import shutil
        from unittest.mock import patch
        import refinement_degap as adapter
        from workspace_layout import initialize_workspace
        from refinement_tools import fingerprint, load_lock

        if not all(
            shutil.which(k)
            for k in (
                "python",
                "hifiasm",
                "seqkit",
                "parallel",
                "nucmer",
                "samtools",
                "minimap2",
                "rg",
            )
        ):
            self.skipTest("full native gap-filling toolchain required")
        r = random.Random(42)
        truth = "".join(r.choices("ACGT", k=60000))
        original = truth[:20000] + "N" * 100 + truth[40000:]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            layout = initialize_workspace(root)

            def write(key, data):
                p = layout.path(key)
                p.parent.mkdir(exist_ok=True, parents=True)
                p.write_text(data)
                return p

            write("data/datasets/a.fa", ">backbone\n" + original + "\n")
            write("data/datasets/b.fa", ">extra\n" + truth + "\n")
            write("grt/q/q3.fa", ">chr1\n" + original + "\n")
            n = len(original)
            write(
                "metadata/grt_final_path.json",
                json.dumps(
                    dict(
                        workflow="gpm_grt_precomputed_v2",
                        schema_version="1",
                        q4_relpath="grt/q/q3.fa",
                        chromosomes=[
                            dict(
                                chr="chr1",
                                q4_length=n,
                                q4_sha256=hashlib.sha256(original.encode()).hexdigest(),
                                segments=[
                                    dict(
                                        segment_id="s",
                                        kind="source",
                                        length=n,
                                        orientation="+",
                                        source=dict(
                                            dataset="A",
                                            contig="backbone",
                                            start=1,
                                            end=n,
                                            orientation="+",
                                        ),
                                    )
                                ],
                            )
                        ],
                    )
                ),
            )
            write(
                "metadata/source_seq_locator.tsv",
                "dataset_name\tseq_name\tfasta_relpath\nA\tbackbone\tdata/datasets/a.fa\nB\textra\tdata/datasets/b.fa\n",
            )
            write(
                "metadata/datasets.tsv",
                "dataset_name\tfasta_relpath\nA\tdata/datasets/a.fa\nB\tdata/datasets/b.fa\n",
            )
            reads = root / "reads.fa"
            reads.write_text(">h1\n" + truth[:20000] + "\n")
            groups = {"hifi": [str(reads)], "ont": []}
            with patch.object(
                adapter,
                "validate_runtime",
                return_value={"lock_sha256": fingerprint(load_lock())},
            ):
                result = adapter.stage_degap(root, groups, 2, run_id="b" * 32)
            staging = Path(result["staging"])
            prov = result["provenance"]
            self.assertEqual(prov["counts"]["closed"], 1)
            self.assertEqual(
                prov["bridges"][0]["evidence"]["bridge_method"],
                "external_contig_bridge",
            )
            final = json.loads((staging / "final_path.json").read_text())
            self.assertEqual(
                final["edits"][0]["evidence"]["assembly_bridge_source"],
                dict(
                    dataset="B", contig="extra", start=20001, end=40000, orientation="+"
                ),
            )
            self.assertIn("B\textra\t", (staging / "sources.tsv").read_text())
            self.assertEqual(
                "".join((staging / "assembly.fa").read_text().splitlines()[1:]), truth
            )
            self.assertTrue(
                any(
                    p.name == "family-result.json"
                    for p in root.rglob("native_units/**/outputs/family-result.json")
                )
            )
