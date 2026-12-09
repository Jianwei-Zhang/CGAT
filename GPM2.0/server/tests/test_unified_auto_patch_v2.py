"""Comprehensive Slice 2 tests: unified v2 auto patch, anchor certificates, Full/Light delivery, and v1 compat."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from job_final_catalog import publish_catalog
from lgz_final import publish_baseline
from post_lgz_telomere_refinement import validate_completion as validate_tel_completion, validate_projection
from project_auto_patch import INDEX as PATCH_INDEX, publish_auto_patch, validate_auto_patch
from project_delivery import INDEX as PROJECT_INDEX, WORKFLOW_V2, project_payload
from project_delivery_publish import auto_delivery_links, publish_current, tel_links, tool_links
from refinement_batch import publish_batch
from refinement_bundle_fixture import create
from refinement_commit import PublicationError
from refinement_policy import DEFAULT_POLICY_ID, generation_id
from refinement_reports import build_tool_report
from run_all_runner import WorkspaceLock
from run_orchestration import sha256_file
from telomere_anchor import (
    ANCHOR_SCHEMA,
    CANDIDATE_ROWS_SCHEMA,
    VERSION_SCHEMA,
    certify_parent_anchors,
    compute_coupled_end_matrix,
    convert_v1_tel_collection,
)
from telomere_batch import run as run_tel_batch
from telomere_catalog import current as current_tel
from telomere_config import save as save_tel_request
from telomere_delivery import build as build_v1_tel_zip, verify as verify_v1_tel_zip
from telomere_path import Genome
from workspace_layout import WorkspaceLayout


RULES = [dict(motif="TTAGGG", chromosome_min_repeat=3, rule_id="animal")]
TRACT = b"TTAGGG" * 5
SUPPORT_MULTI = dict(
    support_tier="multi_molecule",
    bindings=[
        dict(original_id="m1/100/ccs", input_sha256="1" * 64, platform="hifi", conversion="a" * 64, record_index=1),
        dict(original_id="m2/200/ccs", input_sha256="1" * 64, platform="hifi", conversion="a" * 64, record_index=2),
    ],
)


def _setup_minimal_report(layout):
    report = layout.path("report")
    report.mkdir(parents=True, exist_ok=True)
    for name, value in [
        ("manifest.json", "{}"),
        ("report.html", "<html><main>base</main></html>"),
        ("render_report.py", "# fixture"),
    ]:
        (report / name).write_text(value, encoding="utf-8")
    ov = layout.path("06_report/report.html")
    ov.parent.mkdir(parents=True, exist_ok=True)
    ov.write_text("<main>sealed automatic report\n</main>", encoding="utf-8")
    comp = layout.path(".runtime/refinement/completions/gap-base.json")
    comp.parent.mkdir(parents=True, exist_ok=True)
    comp.write_text(json.dumps({"overview_files": {"06_report/report.html": sha256_file(ov)}}), encoding="utf-8")


def _setup_tel_inputs(layout, scratch: Path):
    """Add step3 terminal_status.tsv and a test reads file without mutating sealed LGZ metadata."""
    from telomere_baseline import scan
    with Genome(layout.path("05_final/00_lgz/assembly.fa"), scratch) as g:
        sigs = scan(g, RULES)
    tpath = layout.path("grt/evidence/step3/terminal_status.tsv")
    tpath.parent.mkdir(parents=True, exist_ok=True)
    lines = ["chr\tterminal\tfinal_status\tmatched_rule_ids_json"]
    for k, sig in sigs.items():
        c, s = k.rsplit(".", 1)
        term = "5prime" if s == "L" else "3prime"
        st = "already_present" if sig["present"] else "unresolved"
        lines.append(f"{c}\t{term}\t{st}\t{json.dumps(sig['matched_rule_ids'])}")
    tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    read_file = scratch / "hifi.fa"
    read_file.write_text(">r1\nACGT\n", encoding="utf-8")
    return read_file


@unittest.skipUnless(all(shutil.which(t) for t in ("samtools", "minimap2", "zip")), "samtools/minimap2/zip required")
class UnifiedAutoPatchV2Tests(unittest.TestCase):
    def test_anchor_certificate_boundary_gap_orientation_and_short_chr_matrix(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Build a synthetic parent with:
            # - chr_short (len 300 < W=2000): seg1 (+), seg2 (-)
            # - chr_termgap: terminal gap on L, normal contig on R
            s_short = b"A" * 150 + b"C" * 150
            s_tgap = b"N" * 50 + b"G" * 200
            fa = tmp / "assembly.fa"
            fa.write_bytes(b">chr_short\n" + s_short + b"\n>chr_termgap\n" + s_tgap + b"\n")
            (tmp / "sources.tsv").write_text(
                "dataset\tcontig\tlength\tfasta_path\tpath_scope\torigin\tfasta_sha256\n"
                f"ds1\tc1\t500\t/x\tworkspace\tlgz\t{'1' * 64}\n"
                f"ds1\tc2\t500\t/y\tworkspace\tlgz\t{'2' * 64}\n",
                encoding="utf-8",
            )
            fp = {
                "chromosomes": [
                    {
                        "chr": "chr_short",
                        "length": 300,
                        "sha256": hashlib.sha256(s_short).hexdigest(),
                        "segments": [
                            {
                                "segment_id": "seg-1",
                                "kind": "source",
                                "length": 150,
                                "orientation": "+",
                                "event_id": None,
                                "source": {"dataset": "ds1", "contig": "c1", "start": 11, "end": 160, "orientation": "+"},
                            },
                            {
                                "segment_id": "seg-2",
                                "kind": "source",
                                "length": 150,
                                "orientation": "-",
                                "event_id": None,
                                "source": {"dataset": "ds1", "contig": "c2", "start": 21, "end": 170, "orientation": "-"},
                            },
                        ],
                    },
                    {
                        "chr": "chr_termgap",
                        "length": 250,
                        "sha256": hashlib.sha256(s_tgap).hexdigest(),
                        "segments": [
                            {"segment_id": "gap-L", "kind": "gap", "length": 50, "orientation": None, "event_id": None},
                            {
                                "segment_id": "seg-R",
                                "kind": "source",
                                "length": 200,
                                "orientation": "+",
                                "event_id": None,
                                "source": {"dataset": "ds1", "contig": "c1", "start": 1, "end": 200, "orientation": "+"},
                            },
                        ],
                    },
                ]
            }
            (tmp / "final_path.json").write_text(json.dumps(fp), encoding="utf-8")
            lineage = {
                "parent_id": "lgz",
                "parent_tx": "a" * 64,
                "path_sha256": sha256_file(tmp / "final_path.json"),
                "assembly_sha256": sha256_file(fa),
            }
            with Genome(fa, tmp) as g:
                before = {
                    "chr_short.L": {"present": False},
                    "chr_short.R": {"present": False},
                    "chr_termgap.L": {"present": False},
                    "chr_termgap.R": {"present": False},
                }
                # On chr_short (300bp < 2000bp), L addition is CCCTAA*5, R addition is TTAGGG*5.
                accepted_by_tool = {
                    "degap": {"chr_short.L": b"CCCTAA" * 5, "chr_short.R": b"TTAGGG" * 5},
                    "teloclip": {"chr_short.R": b"TTAGGG" * 8},
                }
                rules = [
                    {"rule_id": "animal", "motif": "TTAGGG", "chromosome_min_repeat": 3},
                    {"rule_id": "animal-rc", "motif": "CCCTAA", "chromosome_min_repeat": 3},
                ]
                matrix = compute_coupled_end_matrix(g, accepted_by_tool, before, rules)
                cert = certify_parent_anchors(tmp, g, lineage, coupled_end_matrix=matrix)
            self.assertEqual(cert["schema"], ANCHOR_SCHEMA)
            by_chr = {c["chrom"]: c for c in cert["chromosomes"]}
            # L cut on '+' [10, 160) is 10; R cut on '-' [20, 170) is 20!
            self.assertEqual(by_chr["chr_short"]["ends"]["L"]["boundary_segment"]["source"]["source_cut"], 10)
            self.assertEqual(by_chr["chr_short"]["ends"]["R"]["boundary_segment"]["source"]["source_cut"], 20)
            self.assertTrue(by_chr["chr_short"]["ends"]["L"]["attachable"])
            self.assertTrue(by_chr["chr_short"]["ends"]["R"]["attachable"])
            # Physical terminal gap on chr_termgap.L must NOT be skipped!
            self.assertFalse(by_chr["chr_termgap"]["ends"]["L"]["attachable"])
            self.assertEqual(by_chr["chr_termgap"]["ends"]["L"]["reason"], "terminal_gap")
            self.assertTrue(by_chr["chr_termgap"]["ends"]["R"]["attachable"])
            # Coupled matrix covers (None, degap) x (None, degap, teloclip) = 2 * 3 = 6 combinations!
            # Because chr_short is 300 bp (< W=2000), adding only one end leaks into the opposite
            # window (compatible=False), while (None, None) and both-ends combinations are compatible!
            matrix_rows = {(r["left"], r["right"]): r["compatible"] for r in cert["coupled_end_matrix"]["chr_short"]}
            self.assertEqual(len(matrix_rows), 6)
            self.assertTrue(matrix_rows[(None, None)])
            self.assertTrue(matrix_rows[("degap", "degap")])
            self.assertTrue(matrix_rows[("degap", "teloclip")])
            self.assertFalse(matrix_rows[("degap", None)])
            self.assertFalse(matrix_rows[(None, "degap")])
            self.assertFalse(matrix_rows[(None, "teloclip")])

    def test_gap_plus_tel_unified_v2_auto_patch_and_full_light_pair(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "job"
            result, _, _ = create(root, with_source_evidence=True, job_outputs=True, project_delivery=True, sequence="GTTTAC")
            layout = WorkspaceLayout.detect(root)
            _setup_minimal_report(layout)
            lock = WorkspaceLock(root, "unified-v2-test")
            lock.acquire()
            self.addCleanup(lock.release)

            publish_baseline(root, lock)
            publish_catalog(root, lock, "1" * 32, {})
            read_file = _setup_tel_inputs(layout, tmp)

            # Step 1: Gap DEGAP publishes -> Gap-only v2 patch + Full/Light pair.
            batch = {
                "batch_id": "2" * 32,
                "status": "staged",
                "exit_code": 0,
                "tools": {"degap": {"status": "staged", "run_id": result["run_id"], "report": build_tool_report(root, result)}},
            }
            completed = publish_batch(root, lock, {"batch": batch, "staged_results": {"degap": result}, "exit_code": 0})
            self.assertEqual(completed["exit_code"], 0)
            from refine_report import automatic_overview_digest
            comp = layout.path(".runtime/refinement/completions/gap-base.json")
            comp.write_text(
                json.dumps({"batch_id": batch["batch_id"], "overview_files": {"06_report/report.html": automatic_overview_digest(layout.path("06_report/report.html"))}}),
                encoding="utf-8",
            )
            publish_catalog(root, lock, batch["batch_id"], batch["tools"])
            gap_only_sha = publish_auto_patch(root, lock)
            validate_auto_patch(layout, gap_only_sha)
            publish_current(root, lock)

            # Step 2: Standalone Tel runs degap (extended) + teloclip (unchanged) on parent=degap.
            req = save_tel_request(
                root,
                {"--telomere-tools": [["degap,teloclip"]], "--baseline": [["gap:degap"]]},
                "tel-run-1",
                {"hifi": [str(read_file)], "ont": []},
                standalone=True,
            )

            def fake_census(l, q3, parent):
                from telomere_baseline import scan
                before = scan(parent, RULES)
                q3s = scan(q3, RULES)
                chrom = next(iter(parent.records))
                targets = [f"{chrom}.R"]
                return RULES, {
                    "motif": "TTAGGG",
                    "counts": {"TTAGGG": 1},
                    "targets": targets,
                    "q3": q3s,
                    "before": before,
                    "discordant": [],
                    "q3_status": {k: ("unresolved" if k in targets else "already_present") for k in before},
                    "skip": None,
                }

            def fake_execute(tool, l, job_dir, parent, counts, groups, threads):
                if tool == "teloclip":
                    return parent.path, "no_candidates", {}, {"recipe": "cgat.tel.clip.additions.v1"}
                chrom = next(iter(parent.records))
                cand = job_dir / "proposal.fa"
                with cand.open("wb") as out:
                    for c, (_, n, hdr) in parent.records.items():
                        seq = parent.seq(c, 0, n) + (TRACT if c == chrom else b"")
                        out.write(hdr + b"\n" + seq + b"\n")
                return (
                    cand,
                    "completed",
                    {f"{chrom}.R": dict(net=len(TRACT), **SUPPORT_MULTI)},
                    {"recipe": "cgat.tel.telseeker.v1"},
                )

            with patch("telomere_batch.census", side_effect=fake_census), patch("telomere_batch.execute", side_effect=fake_execute):
                self.assertEqual(run_tel_batch(layout, lock, req, 1, integrated=False), 0)

            # Validate Tel scientific completion (v2, NO *.telomere.*.zip!).
            ok, msg = validate_tel_completion(root, "tel-run-1")
            self.assertTrue(ok, msg)
            self.assertEqual(list((root / "07_delivery").glob("*.telomere.*.zip")), [])
            tel_proof = current_tel(layout)
            self.assertEqual(tel_proof["schema"], "cgat.telomere-batch.v2")
            ok_proj, msg_proj = validate_projection(root, tel_proof["batch"])
            self.assertTrue(ok_proj, msg_proj)

            # Gap completion receipt validation still passes after unified Gap+Tel advance!
            validate_auto_patch(layout, gap_only_sha)
            tel1_sha = publish_auto_patch(root, lock)

            # Inspect unified <prefix>.auto.patch.zip v2 + Full + Light!
            patch_zip = root / "07_delivery/job.auto.patch.zip"
            with zipfile.ZipFile(patch_zip) as z:
                pidx = json.loads(z.read(PATCH_INDEX).decode("utf-8"))
                self.assertEqual(pidx["schema_version"], 2)
                desc = pidx["descriptor"]
                self.assertEqual(pidx["generation"], generation_id(desc))
                self.assertEqual(desc["policy_id"], DEFAULT_POLICY_ID)
                self.assertEqual(set(desc["gap_variants"]), {"degap"})
                self.assertEqual(len(desc["tel_versions"]), 2)
                self.assertEqual(set(desc["active_versions"]), {"gap:degap", "tel:degap", "tel:teloclip"})
                # Verify portable Tel objects & redaction (no raw read IDs or paths!).
                for vsha, tv in desc["tel_versions"].items():
                    vobj = json.loads(z.read("objects/" + tv["version_object"]).decode("utf-8"))
                    acert = json.loads(z.read("objects/" + tv["anchor_certificate"]).decode("utf-8"))
                    crows = json.loads(z.read("objects/" + tv["candidate_rows"]).decode("utf-8"))
                    self.assertEqual(vobj["schema"], VERSION_SCHEMA)
                    self.assertEqual(acert["schema"], ANCHOR_SCHEMA)
                    self.assertEqual(crows["schema"], CANDIDATE_ROWS_SCHEMA)
                    self.assertNotIn("m1/100/ccs", json.dumps(crows))
                    if tv["tool"] == "degap":
                        self.assertEqual(tv["accepted_edits"], 1)
                        self.assertEqual(len(tv["accepted_sequence_objects"]), 1)
                        self.assertIn("objects/" + tv["accepted_sequence_objects"][0], z.namelist())
                    else:
                        self.assertEqual(tv["accepted_edits"], 0)
                        self.assertEqual(tv["accepted_sequence_objects"], [])

            # Check Full vs Light: identical generation + descriptor; Light omits raw FASTAs
            # (`fasta_available == False`) but embeds automatic refinement sequence objects.
            expected_seqs = sorted(
                set(desc["gap_variants"]["degap"]["accepted_sequence_objects"])
                | {s for tv in desc["tel_versions"].values() for s in tv["accepted_sequence_objects"]}
            )
            self.assertTrue(expected_seqs)
            full_idx = light_idx = None
            for mode in ("full", "light"):
                with zipfile.ZipFile(root / f"07_delivery/job.{mode}.zip") as z:
                    app = json.loads(z.read("job/metadata/grt_app_manifest.json").decode("utf-8"))
                    self.assertEqual(app["workflow"], WORKFLOW_V2)
                    self.assertEqual(app["project_delivery"]["schema_version"], 2)
                    self.assertEqual(app["fasta_available"], mode == "full")
                    self.assertEqual(app["package_kind"], "full" if mode == "full" else "no_fasta")
                    self.assertEqual(any(name.endswith((".fa", ".fasta")) for name in z.namelist()), mode == "full")
                    idx = json.loads(z.read("job/" + PROJECT_INDEX).decode("utf-8"))
                    self.assertEqual(idx["schema_version"], 2)
                    self.assertEqual(idx["generation"], pidx["generation"])
                    self.assertEqual(idx["descriptor"], desc)
                    self.assertEqual(idx["omitted_sequences"], [])
                    for seq_sha in expected_seqs:
                        self.assertEqual(idx["objects"].get(seq_sha), f"project_versions/objects/{seq_sha}")
                        self.assertEqual(
                            hashlib.sha256(z.read(f"job/project_versions/objects/{seq_sha}")).hexdigest(),
                            seq_sha,
                        )
                    if mode == "full":
                        full_idx = idx
                    else:
                        light_idx = idx
            self.assertEqual(full_idx["generation"], light_idx["generation"])

            # Verify links helper resolves both Gap and Tel to the committed pair.
            self.assertEqual(set(auto_delivery_links(layout)), {"full", "light", "auto"})
            self.assertEqual(set(tel_links(layout, tel_proof["batch"])), {"full", "light", "auto"})
            self.assertEqual(
                set(tool_links(layout, "degap", result["run_id"], desc["gap_variants"]["degap"]["light_manifest"])),
                {"full", "light", "auto"},
            )

            # Step 3: Partial rerun (only telocomp runs and fails; degap+teloclip retained on same parent!).
            req2 = save_tel_request(
                root,
                {"--telomere-tools": [["telocomp"]], "--baseline": [["gap:degap"]]},
                "tel-run-2",
                {"hifi": [str(read_file)], "ont": []},
                standalone=True,
            )
            with patch("telomere_batch.census", side_effect=fake_census), patch(
                "telomere_batch.execute", side_effect=RuntimeError("native boom")
            ):
                self.assertEqual(run_tel_batch(layout, lock, req2, 1, integrated=False), 1)
            with zipfile.ZipFile(patch_zip) as z:
                pidx2 = json.loads(z.read(PATCH_INDEX).decode("utf-8"))
            tel_attempts = pidx2["descriptor"]["attempts"]["tel"]["tools"]
            self.assertEqual(tel_attempts["telocomp"]["status"], "failed")
            self.assertIsNone(tel_attempts["telocomp"]["version_sha256"])
            self.assertEqual(tel_attempts["degap"]["origin"], "retained_same_parent")
            self.assertEqual(tel_attempts["teloclip"]["origin"], "retained_same_parent")
            self.assertNotIn("tel:telocomp", pidx2["descriptor"]["active_versions"])
            self.assertIn("tel:degap", pidx2["descriptor"]["active_versions"])
            # Resumed-run regression: after tel-run-2 supersedes tel-run-1 for the same gap_fp,
            # BOTH gap_only_sha AND tel1_sha remain valid for compaction!
            tel2_sha = publish_auto_patch(root, lock)
            self.assertNotEqual(tel2_sha, tel1_sha)
            validate_auto_patch(layout, gap_only_sha)
            validate_auto_patch(layout, tel1_sha)
            validate_auto_patch(layout, tel2_sha)

    def test_v1_telomere_collection_verify_and_verified_conversion_to_v2(self):
        """Historical v1 .telomere.<batch>.zip verification and verified v1->v2 conversion stay intact."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "job"
            create(root, with_source_evidence=True, job_outputs=True, project_delivery=True, sequence="GTTTAC")
            layout = WorkspaceLayout.detect(root)
            lock = WorkspaceLock(root, "v1-compat")
            lock.acquire()
            self.addCleanup(lock.release)
            publish_baseline(root, lock)
            _setup_tel_inputs(layout, tmp)
            parent_dir = layout.path("05_final/00_lgz")
            lineage = {
                "parent_id": "lgz",
                "parent_tx": sha256_file(parent_dir / "final_path.json"),
                "assembly_sha256": sha256_file(parent_dir / "assembly.fa"),
                "path_sha256": sha256_file(parent_dir / "final_path.json"),
                "provenance_sha256": sha256_file(parent_dir / "provenance.json"),
                "lgz_sha256": sha256_file(parent_dir / "assembly.fa"),
                "parent_metrics": {},
            }
            # Build a genuine historical v1 .telomere.<batch>.zip with 1 unchanged variant using telomere_delivery.build
            from telomere_batch import materialize
            from telomere_baseline import scan
            from telomere_report import end_rows, write as write_report

            with Genome(parent_dir / "assembly.fa", tmp) as parent_g:
                before = scan(parent_g, RULES)
                decisions = {
                    k: dict(
                        target=False,
                        before=b,
                        after=b,
                        native_delta_bp=0,
                        accepted_delta_bp=0,
                        decision="unchanged",
                        reason="no_candidate",
                    )
                    for k, b in before.items()
                }
                counts = dict(motif="TTAGGG", counts={"TTAGGG": 1}, targets=[], q3=before, before=before,
                              discordant=[], q3_status={k: "already_present" for k in before}, skip=None)
                vdir = tmp / "var-degap"
                vpatch = tmp / "var-patch/patches.fa"
                rows = end_rows("f" * 32, lineage, "degap", counts, "no_candidates", decisions)
                materialize(vdir, vpatch, parent_g, lineage, "tel-lgz-degap", {}, decisions, RULES, rows, {}, "e" * 32)
            rep = tmp / "rep"
            tools = {"degap": {"status": "published", "attempt": "e" * 32, "native_executed": True, "native_status": "no_candidates", "accepted": 0}}
            write_report(rep, "f" * 32, lineage, counts, tools, rows)
            v1_zip = tmp / "job.telomere.v1.zip"
            build_v1_tel_zip(v1_zip, parent_dir, {"tel-lgz-degap": (vdir, vpatch)}, rep, lineage)
            # 1. Historical v1 verify works untouched.
            verified = verify_v1_tel_zip(v1_zip)
            self.assertEqual(verified["schema"], "cgat.telomere-server-delivery.v1")
            # 2. Verified v1 -> v2 conversion binds parent and produces certified anchors + portable rows.
            with patch("lgz_step3.load_locked_telomere_rules", return_value=RULES):
                converted = convert_v1_tel_collection(root, v1_zip)
            self.assertEqual(converted["batch"], "f" * 32)
            self.assertIn("tel-lgz-degap", converted["variants"])
            art = converted["variants"]["tel-lgz-degap"]
            self.assertEqual(art["version_object"]["schema"], VERSION_SCHEMA)
            self.assertEqual(art["anchor_certificate"]["schema"], ANCHOR_SCHEMA)
            self.assertEqual(art["candidate_rows"]["schema"], CANDIDATE_ROWS_SCHEMA)

    def test_role_collision_rejected_in_project_delivery(self):
        """A sequence digest colliding with a required metadata object must fail closed."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            staging = tmp / "job"
            (staging / "metadata").mkdir(parents=True)
            fp = {"chromosomes": []}
            fp_bytes = json.dumps(fp, sort_keys=True, separators=(",", ":")).encode()
            (staging / "metadata/grt_final_path.json").write_bytes(fp_bytes)
            app_base_sha = hashlib.sha256(fp_bytes).hexdigest()
            app = {
                "schema_version": "4",
                "fasta_available": False,
                "q4_artifact_sha256": "1" * 64,
                "final_path_sha256": app_base_sha,
            }
            (staging / "metadata/grt_app_manifest.json").write_text(json.dumps(app))
            baseline = {
                "final_path_sha256": app_base_sha,
                "final_path_file_sha256": app_base_sha,
                "assembly_sha256": "1" * 64,
            }
            # Construct a malicious v2 auto patch where accepted_sequence_objects includes app_base_sha!
            desc = {
                "schema": "cgat.refinement-generation.v2",
                "policy_id": DEFAULT_POLICY_ID,
                "baseline": baseline,
                "baseline_app_path": app_base_sha,
                "origin": {"mode": "A", "backbone_mode": "reference_guided", "reference_mode": "reference"},
                "gap_variants": {},
                "tel_versions": {
                    "2" * 64: {
                        "version_object": app_base_sha,
                        "anchor_certificate": app_base_sha,
                        "candidate_rows": app_base_sha,
                        "accepted_sequence_objects": [app_base_sha],
                    }
                },
                "active_versions": {},
                "attempts": {"gap": {"batch_id": None, "status": None, "tools": {}}, "tel": {"batch_id": None, "parent_id": None, "parent_tx": None, "status": "not_requested", "tools": {}}},
            }
            idx = {"schema": "cgat.project-auto-refinement-patch", "schema_version": 2, "generation": generation_id(desc), "descriptor": desc}
            bad_zip = tmp / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as z:
                z.writestr(PATCH_INDEX, json.dumps(idx))
                z.writestr("objects/" + app_base_sha, fp_bytes)
            with self.assertRaisesRegex(PublicationError, "role collision"):
                project_payload(staging, "light", baseline, bad_zip, patch_sha=sha256_file(bad_zip))

    def test_tel_only_positive_run_and_v1_auto_patch_compat(self):
        """Tel-only run produces v2 patch + Full/Light; v1 auto patch still reads via project_payload."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "job"
            create(root, with_source_evidence=True, job_outputs=True, project_delivery=True, sequence="GTTTAC")
            layout = WorkspaceLayout.detect(root)
            _setup_minimal_report(layout)
            lock = WorkspaceLock(root, "tel-only-v2")
            lock.acquire()
            self.addCleanup(lock.release)
            publish_baseline(root, lock)
            publish_catalog(root, lock, "1" * 32, {})
            read_file = _setup_tel_inputs(layout, tmp)

            # Baseline-only pair first -> no auto patch
            publish_current(root, lock)
            self.assertFalse((root / "07_delivery/job.auto.patch.zip").exists())

            # Run Tel-only (zero Gap publications) against parent=lgz
            req = save_tel_request(
                root,
                {"--telomere-tools": [["teloclip"]], "--baseline": [["lgz"]]},
                "tel-only-1",
                {"hifi": [str(read_file)], "ont": []},
                standalone=True,
            )

            def fake_census(l, q3, parent):
                from telomere_baseline import scan
                before = scan(parent, RULES)
                q3s = scan(q3, RULES)
                chrom = next(iter(parent.records))
                targets = [f"{chrom}.R"]
                return RULES, {
                    "motif": "TTAGGG",
                    "counts": {"TTAGGG": 1},
                    "targets": targets,
                    "q3": q3s,
                    "before": before,
                    "discordant": [],
                    "q3_status": {k: ("unresolved" if k in targets else "already_present") for k in before},
                    "skip": None,
                }

            def fake_exec(tool, l, job_dir, parent, counts, groups, threads):
                chrom = next(iter(parent.records))
                cand = job_dir / "proposal.fa"
                with cand.open("wb") as out:
                    for c, (_, n, hdr) in parent.records.items():
                        seq = parent.seq(c, 0, n) + (TRACT if c == chrom else b"")
                        out.write(hdr + b"\n" + seq + b"\n")
                return cand, "completed", {f"{chrom}.R": dict(net=len(TRACT), **SUPPORT_MULTI)}, {"recipe": "cgat.tel.clip.additions.v1"}

            with patch("telomere_batch.census", side_effect=fake_census), patch("telomere_batch.execute", side_effect=fake_exec):
                self.assertEqual(run_tel_batch(layout, lock, req, 1, integrated=False), 0)

            # Baseline-only Gap validation (expected=None) still passes when Tel-only v2 patch exists!
            validate_auto_patch(layout, None)
            patch_zip = root / "07_delivery/job.auto.patch.zip"
            self.assertTrue(patch_zip.is_file())
            with zipfile.ZipFile(patch_zip) as z:
                pidx = json.loads(z.read(PATCH_INDEX).decode("utf-8"))
            self.assertEqual(pidx["schema_version"], 2)
            self.assertEqual(pidx["descriptor"]["gap_variants"], {})
            self.assertEqual(set(pidx["descriptor"]["active_versions"]), {"tel:teloclip"})
            # Light keeps fasta_available=False (no raw FASTAs) while embedding Tel accepted sequence objects.
            with zipfile.ZipFile(root / "07_delivery/job.light.zip") as z:
                lapp = json.loads(z.read("job/metadata/grt_app_manifest.json").decode("utf-8"))
                self.assertIs(lapp["fasta_available"], False)
                self.assertFalse(any(name.endswith((".fa", ".fasta")) for name in z.namelist()))
                lidx = json.loads(z.read("job/" + PROJECT_INDEX).decode("utf-8"))
                tel_v = next(iter(pidx["descriptor"]["tel_versions"].values()))
                self.assertEqual(lidx["omitted_sequences"], [])
                self.assertTrue(tel_v["accepted_sequence_objects"])
                for seq_sha in tel_v["accepted_sequence_objects"]:
                    self.assertEqual(lidx["objects"].get(seq_sha), f"project_versions/objects/{seq_sha}")
                    self.assertEqual(
                        hashlib.sha256(z.read(f"job/project_versions/objects/{seq_sha}")).hexdigest(),
                        seq_sha,
                    )
                self.assertEqual(lidx["generation"], pidx["generation"])

            # Verify legacy v1 auto patch embeds refinement sequence objects in both full and light modes.
            fp = {"chromosomes": []}
            fp_bytes = json.dumps(fp, sort_keys=True, separators=(",", ":")).encode()
            fp_sha = hashlib.sha256(fp_bytes).hexdigest()
            v1_base = {"final_path_sha256": fp_sha, "assembly_sha256": "1" * 64}
            v1_seq = b">patch1\nACGTACGT\n"
            v1_seq_sha = hashlib.sha256(v1_seq).hexdigest()
            v1_lm = json.dumps({"files": {}}, sort_keys=True, separators=(",", ":")).encode()
            v1_lm_sha = hashlib.sha256(v1_lm).hexdigest()
            v1_patch = tmp / "legacy.auto.patch.zip"
            with zipfile.ZipFile(v1_patch, "w") as z:
                z.writestr(
                    PATCH_INDEX,
                    json.dumps({
                        "schema": "cgat.project-auto-refinement-patch",
                        "schema_version": 1,
                        "baseline": v1_base,
                        "baseline_app_path": fp_sha,
                        "variants": {
                            "degap": {
                                "run_id": "r1",
                                "light_manifest": v1_lm_sha,
                                "accepted_sequence_objects": [v1_seq_sha],
                            }
                        },
                    }),
                )
                z.writestr("objects/" + fp_sha, fp_bytes)
                z.writestr("objects/" + v1_lm_sha, v1_lm)
                z.writestr("objects/" + v1_seq_sha, v1_seq)
            for v1_mode in ("full", "light"):
                staging = tmp / f"v1-stage-{v1_mode}"
                (staging / "metadata").mkdir(parents=True)
                (staging / "metadata/grt_final_path.json").write_bytes(fp_bytes)
                (staging / "metadata/grt_app_manifest.json").write_text(
                    json.dumps({
                        "schema_version": "4",
                        "fasta_available": v1_mode == "full",
                        "q4_artifact_sha256": "1" * 64,
                        "final_path_sha256": fp_sha,
                    })
                )
                res_v1 = project_payload(staging, v1_mode, v1_base, v1_patch, patch_sha=sha256_file(v1_patch))
                self.assertEqual(res_v1["schema_version"], 1)
                self.assertEqual(res_v1["mode"], v1_mode)
                self.assertEqual(res_v1["omitted_sequences"], [])
                self.assertEqual(res_v1["objects"].get(v1_seq_sha), f"project_versions/objects/{v1_seq_sha}")
                self.assertEqual((staging / f"project_versions/objects/{v1_seq_sha}").read_bytes(), v1_seq)

    def test_gap_auto_patch_matches_after_completion_and_project_delivery(self):
        """Passing gap_batch before writing completion keeps publish_current idempotent for compaction."""
        from refine_report import automatic_overview_digest
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "job"
            result, _, _ = create(root, with_source_evidence=True, job_outputs=True, project_delivery=True, sequence="GTTTAC")
            layout = WorkspaceLayout.detect(root)
            report = layout.path("report")
            report.mkdir(parents=True, exist_ok=True)
            for name, value in [
                ("manifest.json", "{}"),
                ("report.html", "<html><main>base</main></html>"),
                ("render_report.py", "# fixture"),
            ]:
                (report / name).write_text(value, encoding="utf-8")
            ov = layout.path("06_report/report.html")
            ov.parent.mkdir(parents=True, exist_ok=True)
            ov.write_text("<main>sealed automatic report\n</main>", encoding="utf-8")

            lock = WorkspaceLock(root, "gap-order-v2")
            lock.acquire()
            self.addCleanup(lock.release)
            publish_baseline(root, lock)
            publish_catalog(root, lock, "1" * 32, {})

            batch = {
                "batch_id": "4" * 32,
                "status": "staged",
                "exit_code": 0,
                "tools": {"degap": {"status": "staged", "run_id": result["run_id"], "report": build_tool_report(root, result)}},
            }
            completed = publish_batch(root, lock, {"batch": batch, "staged_results": {"degap": result}, "exit_code": 0})
            self.assertEqual(completed["exit_code"], 0)
            published_batch = completed["batch"]
            publish_catalog(root, lock, published_batch["batch_id"], published_batch["tools"])

            # Mirror post_lgz_refinement.py: publish auto patch BEFORE completion JSON exists.
            sha_before_completion = publish_auto_patch(root, lock, gap_batch=published_batch)
            comp_dir = layout.path(".runtime/refinement/completions")
            comp_dir.mkdir(parents=True, exist_ok=True)
            (comp_dir / "gap-run-1.json").write_text(
                json.dumps({
                    "batch_id": published_batch["batch_id"],
                    "auto_patch_sha256": sha_before_completion,
                    "overview_files": {"06_report/report.html": automatic_overview_digest(ov)},
                }),
                encoding="utf-8",
            )

            # Mirror parent post_lgz_refinement.py: publish_current calls publish_auto_patch(gap_batch=None)
            # AFTER completion JSON exists, then compact_after_delivery calls validate_auto_patch.
            publish_current(root, lock)
            validate_auto_patch(layout, sha_before_completion)
            patch_zip = root / "07_delivery/job.auto.patch.zip"
            self.assertEqual(sha256_file(patch_zip), sha_before_completion)
            with zipfile.ZipFile(patch_zip) as z:
                pidx = json.loads(z.read(PATCH_INDEX).decode("utf-8"))
            self.assertEqual(pidx["descriptor"]["attempts"]["gap"]["batch_id"], published_batch["batch_id"])


if __name__ == "__main__":
    unittest.main()
