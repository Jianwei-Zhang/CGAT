"""Comprehensive Slice 3 tests: unified manual v3 batches (Gap + multi-tool Tel), priority v2, and compat."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from manual_genome import winners
from manual_snapshot import FILE as SNAPSHOT_FILE, RESULTS_V3, TASKS_V3
from project_manual_roundtrip_fixture import generate
from refine import MANIFEST, check_manifest, prepare_batch, read_tasks
from refine_run import execute_manual, publish_results
from report_overview_data import manual_batches
from run_all_runner import WorkspaceLock
from run_orchestration import sha256_file
from workspace_layout import WorkspaceLayout


def _sha(b: bytes | str) -> str:
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode("utf-8")).hexdigest()


def _make_v3_archive(
    root: Path,
    tag: str,
    *,
    chr_name: str = "染色体.1",
    gap_tools=("degap", "tgsgapcloser", "quartet", "lrgapcloser"),
    tel_l_tools=("degap", "teloclip", "telocomp"),
    tel_r_tools=("teloclip", "telocomp"),
    tel_motif: str = "TTAGGG",
    reads_path: Path | None = None,
    include_gap: bool = True,
    include_tel: bool = True,
):
    layout = WorkspaceLayout.detect(root)
    base = json.loads(layout.path("metadata/grt_final_path.json").read_text(encoding="utf-8"))
    origin = sha256_file(layout.path(base["q4_relpath"]))
    objects: dict[str, bytes] = {}

    def ctg(sid: str, payload: bytes, start: int, end: int):
        h = _sha(payload)
        objects[h] = payload
        strand = start > end
        n = len(payload)
        w = dict(kind="ctg", segment_id=sid, dataset="App-assembly", contig=sid, start=start, end=end)
        m = dict(
            dataset="App-assembly",
            name=sid,
            length=max(start, end),
            start=min(start, end),
            end=max(start, end),
            fasta_sha256=None,
            interval_sha256=h,
        )
        return dict(witness=w, plan=dict(members=[m], start=n if strand else 1, end=1 if strand else n))

    # Build a chromosome > 2000bp so L and R windows do not couple unintentionally.
    left_body = b"ACGT" + b"G" * 1200
    right_body = b"C" * 1200 + b"TGCA"
    left = ctg("ctg-L", left_body, 1, len(left_body))
    right = ctg("ctg-R", right_body, len(right_body), 1)
    gap = dict(witness=dict(kind="gap", segment_id="gap-1", gap_bp=20), plan=None)
    snapshot = dict(
        schema="cgat.manual-assembly-snapshot.v1",
        origin_fasta_sha256=origin,
        objects={k: len(v) for k, v in objects.items()},
        chromosomes=[dict(chr=chr_name, segments=[left, gap, right])],
    )
    snap_bytes = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    loci = []
    if include_gap:
        gid = _sha(json.dumps([chr_name, "gap", "gap-1"], ensure_ascii=False, separators=(",", ":")))
        loci.append(
            dict(
                id=gid,
                chr=chr_name,
                kind="gap",
                target="gap-1",
                gap_bp=20,
                tools=list(gap_tools),
                witnesses={"seqleft": left["witness"], "target": gap["witness"], "seqright": right["witness"]},
                seed_plans={"seqleft": left["plan"], "seqright": right["plan"]},
            )
        )
    if include_tel:
        tl_id = _sha(json.dumps([chr_name, "tel_left", "ctg-L"], ensure_ascii=False, separators=(",", ":")))
        loci.append(
            dict(
                id=tl_id,
                chr=chr_name,
                kind="tel_left",
                target="ctg-L",
                motif=tel_motif,
                tools=list(tel_l_tools),
                witnesses={"endpoint": left["witness"]},
                seed_plans={"endpoint": left["plan"]},
            )
        )
        tr_id = _sha(json.dumps([chr_name, "tel_right", "ctg-R"], ensure_ascii=False, separators=(",", ":")))
        loci.append(
            dict(
                id=tr_id,
                chr=chr_name,
                kind="tel_right",
                target="ctg-R",
                motif=tel_motif,
                tools=list(tel_r_tools),
                witnesses={"endpoint": right["witness"]},
                seed_plans={"endpoint": right["plan"]},
            )
        )
    reads = {"hifi": [{"path": str(reads_path), "sha256": sha256_file(reads_path)}] if reads_path else [], "ont": []}
    manifest = dict(
        schema=TASKS_V3,
        policy_id="locus-priority-v2",
        export_id=_sha(tag),
        origin_fasta_sha256=origin,
        snapshot_sha256=_sha(snap_bytes),
        reads=reads,
        loci=loci,
    )
    archive = root.parent / f"{tag}.tasks.zip"
    with ZipFile(archive, "w") as z:
        z.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False))
        z.writestr(SNAPSHOT_FILE, snap_bytes)
        for h, payload in objects.items():
            z.writestr("snapshot_objects/" + h, payload)
    return archive, manifest, left_body, right_body


@unittest.skipUnless(shutil.which("samtools"), "samtools required for snapshot indexing")
class UnifiedManualV3Tests(unittest.TestCase):
    def test_v3_manifest_validation_rejects_invalid_shapes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "job"
            generate(root)
            archive, manifest, _, _ = _make_v3_archive(root, "valid")
            # Valid passes
            check_manifest(manifest)

            # Empty tools rejected (never normalized back to DEGAP)
            bad = json.loads(json.dumps(manifest))
            bad["loci"][0]["tools"] = []
            with self.assertRaises(ValueError):
                check_manifest(bad)

            # Wrong v2 Gap order (LR before TGS) rejected
            bad = json.loads(json.dumps(manifest))
            bad["loci"][0]["tools"] = ["degap", "lrgapcloser", "tgsgapcloser"]
            with self.assertRaises(ValueError):
                check_manifest(bad)

            # Alias telseeker rejected in canonical v3 task export
            bad = json.loads(json.dumps(manifest))
            bad["loci"][1]["tools"] = ["telseeker", "teloclip"]
            with self.assertRaises(ValueError):
                check_manifest(bad)

            # Cross-family tool rejected
            bad = json.loads(json.dumps(manifest))
            bad["loci"][1]["tools"] = ["quartet"]
            with self.assertRaises(ValueError):
                check_manifest(bad)

            # Unknown policy rejected
            bad = json.loads(json.dumps(manifest))
            bad["policy_id"] = "locus-priority-v99"
            with self.assertRaises(ValueError):
                check_manifest(bad)

    def test_v3_mixed_gap_and_multitool_tel_execution_admission_and_dedup_zip(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "job"
            generate(root)
            layout = WorkspaceLayout.detect(root)
            page = layout.path("06_report/report.html")
            page.write_text("<main>sealed automatic report</main>", encoding="utf-8")
            # Install locked telomere rules (complete grt_telomere_rules.tsv columns)
            rules_path = layout.path("metadata/grt_telomere_rules.tsv")
            rules_path.parent.mkdir(parents=True, exist_ok=True)
            rules_path.write_text(
                "rule_id\tmotif\tchromosome_min_repeat\tdonor_min_repeat\tmin_telomere_bp\tsource\tprovenance\n"
                "animal\tTTAGGG\t3\t3\t18\tfixture\t[]\n"
                "animal-rc\tCCCTAA\t3\t3\t18\tfixture\t[]\n",
                encoding="utf-8",
            )
            read_file = tmp / "hifi.fa"
            read_file.write_text(">r1\nACGTACGT\n", encoding="utf-8")
            archive, manifest, left_body, right_body = _make_v3_archive(
                root, "mixed-v3", reads_path=read_file
            )
            batch, task = read_tasks(archive)
            prep = prepare_batch(root, archive)
            self.assertTrue(all(r["status"] == "prepared" for r in prep["loci"]))

            # Mock Gap run_tool: tgsgapcloser & lrgapcloser both close with IDENTICAL bytes -> TGS wins under v2 + dedup ZIP!
            shared_gap_seq = b"AAAACCCC"
            shared_gap_sha = _sha(shared_gap_seq)
            tel_l_ext = b"CCCTAA" * 5
            tel_r_clip = b"TTAGGG" * 4
            tel_r_comp = b"TTAGGG" * 10  # longer, lower-ranked -> teloclip MUST win under locus-priority-v2!
            support_ok = dict(
                support_tier="single_molecule_best",
                bindings=[dict(original_id="m1", input_sha256=sha256_file(read_file), platform="hifi", conversion="c" * 64, record_index=1)],
            )

            def fake_gap_run_tool(l, bdir, locus, tool, seeds, prepared_rec, groups, rfps, rids, threads, lock_obj, rt, tool_override=None, *, v3=False):
                self.assertTrue(v3)
                if tool in ("tgsgapcloser", "lrgapcloser"):
                    pfile = tmp / f"gap-{tool}.seq"
                    pfile.write_bytes(shared_gap_seq)
                    patch_obj = {
                        "operation": "replace_gap",
                        "original_length": 20,
                        "original_sha256": _sha(b"N" * 20),
                        "path": f"patches/{shared_gap_sha}.seq",
                        "length": len(shared_gap_seq),
                        "sha256": shared_gap_sha,
                    }
                    return {"locus_id": locus["id"], "family": "gap", "tool": tool, "status": "closed", "reason": None, "patch": patch_obj}, pfile
                return {"locus_id": locus["id"], "family": "gap", "tool": tool, "status": "no_candidate", "reason": "original_gap_unchanged", "patch": None}, None

            def fake_tel_execute(tool, l, attempt_dir, parent_genome, census_stub, groups, threads):
                chrom = "染色体.1"
                cand = attempt_dir / f"cand-{tool}.fa"
                body = parent_genome.seq(chrom, 0, parent_genome.records[chrom][1])
                hdr = parent_genome.records[chrom][2]
                if tool == "degap":
                    # Only L was requested for degap; give valid verified addition on L!
                    self.assertEqual(census_stub["targets"], [f"{chrom}.L"])
                    cand.write_bytes(hdr + b"\n" + tel_l_ext + body + b"\n")
                    return cand, "completed", {f"{chrom}.L": dict(net=len(tel_l_ext), **support_ok)}, {"recipe": "cgat.tel.telseeker.v1"}
                if tool == "teloclip":
                    # Both L and R requested: L gets bogus non-telomeric bases (rejected!), R gets valid tel_r_clip!
                    bad_l = b"GGGGGG" * 4
                    cand.write_bytes(hdr + b"\n" + bad_l + body + tel_r_clip + b"\n")
                    return (
                        cand,
                        "completed",
                        {
                            f"{chrom}.L": dict(net=len(bad_l), **support_ok),
                            f"{chrom}.R": dict(net=len(tel_r_clip), **support_ok),
                        },
                        {"recipe": "cgat.tel.clip.additions.v1"},
                    )
                if tool == "telocomp":
                    # Both L and R requested: L gets unverified read support (rejected!), R gets longer valid tel_r_comp!
                    cand.write_bytes(hdr + b"\n" + tel_l_ext + body + tel_r_comp + b"\n")
                    return (
                        cand,
                        "completed",
                        {
                            f"{chrom}.L": dict(net=len(tel_l_ext), support_tier=None, bindings=[]),
                            f"{chrom}.R": dict(net=len(tel_r_comp), **support_ok),
                        },
                        {"recipe": "cgat.tel.comp.max.v1"},
                    )
                raise AssertionError(tool)

            bdir = layout.path("04_refinement/manual/" + batch)
            lock = WorkspaceLock(root, "manual-v3-exec")
            lock.acquire()
            self.addCleanup(lock.release)
            with (
                patch("refine_run.validate_runtime", return_value={"ok": True}),
                patch("refine_run.verify_engine", return_value=None),
                patch("refine_run.run_tool", side_effect=fake_gap_run_tool),
                patch("manual_telomere.resolve_tel_runtime", return_value={"ok": True}),
                patch("manual_telomere.execute_tel_recipe", side_effect=fake_tel_execute),
            ):
                out = execute_manual(layout, bdir, prep, task, {}, 1)

            patch_zip = Path(out["delivery"])
            self.assertEqual(patch_zip.name, f"job.manual-{batch[:16]}.patch.zip")
            with ZipFile(patch_zip) as z:
                names = z.namelist()
                # Shared Gap blob referenced by both tgsgapcloser & lrgapcloser appears ONCE in ZIP!
                self.assertEqual(names.count(f"patches/{shared_gap_sha}.seq"), 1)
                self.assertEqual(len(names), len(set(names)))
                res = json.loads(z.read("refinement_results.json").decode("utf-8"))
            self.assertEqual(res["schema"], RESULTS_V3)
            self.assertEqual(res["policy_id"], "locus-priority-v2")

            # Exact 1:1 row matrix: 4 Gap + 3 Tel-L + 2 Tel-R = 9 rows.
            self.assertEqual(len(res["results"]), 9)
            by_pair = {(r["locus_id"], r["tool"]): r for r in res["results"]}
            gap_id, tl_id, tr_id = [l["id"] for l in task["loci"]]

            # Check locus-priority-v2 winners:
            # - Gap: tgsgapcloser beats lrgapcloser!
            # - Tel-L: degap extended; teloclip rejected (no_new_terminal_signal); telocomp rejected (unverified_read_support)!
            # - Tel-R: teloclip beats LONGER telocomp!
            self.assertEqual(res["assembly"]["selected"], {gap_id: "tgsgapcloser", tl_id: "degap", tr_id: "teloclip"})
            self.assertEqual(by_pair[(tl_id, "teloclip")]["status"], "rejected")
            self.assertEqual(by_pair[(tl_id, "teloclip")]["reason"], "no_new_terminal_signal")
            self.assertEqual(by_pair[(tl_id, "telocomp")]["status"], "rejected")
            self.assertEqual(by_pair[(tl_id, "telocomp")]["reason"], "unverified_read_support")
            self.assertEqual(by_pair[(tr_id, "telocomp")]["status"], "extended")

            # Verify reconstructed Server default FASTA matches exact composed bytes!
            # right_body = C*1200 + TGCA, reversed-complemented = TGCA + G*1200!
            rc_right = right_body.translate(bytes.maketrans(b"ACGT", b"TGCA"))[::-1]
            expected_seq = tel_l_ext + left_body + shared_gap_seq + rc_right + tel_r_clip
            fasta_text = Path(out["fasta"]).read_text(encoding="utf-8")
            header, *seq_lines = fasta_text.splitlines()
            self.assertEqual(header, ">染色体.1")
            self.assertEqual("".join(seq_lines).encode("ascii"), expected_seq)

            # Verify report_manual_story reads v3 cleanly!
            batches = {b["batch_sha256"]: b for b in manual_batches(layout)}
            self.assertIn(batch, batches)
            story = batches[batch]["story"]
            self.assertEqual(story["loci"][gap_id]["selected"], "tgsgapcloser")
            self.assertEqual(story["loci"][tr_id]["selected"], "teloclip")

    def test_v3_zero_win_metadata_only_and_unresolvable_motif(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "job"
            generate(root)
            layout = WorkspaceLayout.detect(root)
            layout.path("06_report/report.html").write_text("<main>base</main>", encoding="utf-8")
            # No locked rule for AAAAAC -> unresolvable_motif_rule (rejected, zero wins, valid metadata-only ZIP!)
            rules_path = layout.path("metadata/grt_telomere_rules.tsv")
            rules_path.parent.mkdir(parents=True, exist_ok=True)
            rules_path.write_text(
                "rule_id\tmotif\tchromosome_min_repeat\tdonor_min_repeat\tmin_telomere_bp\tsource\tprovenance\n"
                "animal\tTTAGGG\t3\t3\t18\tfixture\t[]\n",
                encoding="utf-8",
            )
            archive, _, _, _ = _make_v3_archive(
                root, "zero-win", include_gap=False, tel_motif="AAAAAC", tel_l_tools=("degap", "teloclip"), tel_r_tools=("telocomp",)
            )
            batch, task = read_tasks(archive)
            prep = prepare_batch(root, archive)
            bdir = layout.path("04_refinement/manual/" + batch)
            lock = WorkspaceLock(root, "manual-v3-zero")
            lock.acquire()
            self.addCleanup(lock.release)
            out = execute_manual(layout, bdir, prep, task, {}, 1)
            with ZipFile(out["delivery"]) as z:
                self.assertEqual(z.namelist(), ["refinement_results.json"])
                res = json.loads(z.read("refinement_results.json").decode("utf-8"))
            self.assertEqual(res["schema"], RESULTS_V3)
            self.assertTrue(all(r["status"] == "rejected" and r["reason"] == "unresolvable_motif_rule" for r in res["results"]))
            self.assertTrue(all(v is None for v in res["assembly"]["selected"].values()))

    def test_winners_fail_closed_on_missing_extra_or_zero_length_tel_rows(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "job"
            generate(root)
            _, manifest, _, _ = _make_v3_archive(root, "check-rows", gap_tools=("degap",), tel_l_tools=("degap",), tel_r_tools=("teloclip",))
            gid, tl_id, tr_id = [l["id"] for l in manifest["loci"]]
            valid_rows = [
                {"locus_id": gid, "family": "gap", "tool": "degap", "status": "no_candidate", "reason": "none", "patch": None},
                {"locus_id": tl_id, "family": "tel", "tool": "degap", "status": "no_candidate", "reason": "none", "patch": None},
                {"locus_id": tr_id, "family": "tel", "tool": "teloclip", "status": "no_candidate", "reason": "none", "patch": None},
            ]
            self.assertEqual(winners(manifest, valid_rows), {gid: None, tl_id: None, tr_id: None})
            # Missing row
            with self.assertRaisesRegex(ValueError, "missing"):
                winners(manifest, valid_rows[:-1])
            # Extra row
            with self.assertRaisesRegex(ValueError, "does not belong"):
                winners(manifest, [*valid_rows, {"locus_id": tr_id, "family": "tel", "tool": "telocomp", "status": "no_candidate", "patch": None}])
            # Zero-length Tel patch rejected
            bad_tel = list(valid_rows)
            bad_tel[1] = {
                "locus_id": tl_id,
                "family": "tel",
                "tool": "degap",
                "status": "extended",
                "patch": {"operation": "prepend_tel", "length": 0, "sha256": _sha(b""), "path": "patches/x.seq", "original_length": 10, "original_sha256": _sha(b"A" * 10)},
            }
            with self.assertRaisesRegex(ValueError, "positive length"):
                winners(manifest, bad_tel)


if __name__ == "__main__":
    unittest.main()
