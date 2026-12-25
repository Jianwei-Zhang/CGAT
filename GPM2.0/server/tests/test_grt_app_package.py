from __future__ import annotations

import csv
import hashlib
import json
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_TOOLS = REPO_ROOT / "server/tools"
FIXTURE_ROOT = REPO_ROOT / "tests/fixtures/grt_contract_v2/valid/gpm_server"
sys.path.insert(0, str(SERVER_TOOLS))

import grt_app_package  # noqa: E402
from grt_display_evidence import build_display_evidence  # noqa: E402


class GrtAppPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE_ROOT, self.source)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_frozen_baseline_is_readonly_but_private_projection_can_be_updated(self):
        marks = self.source / "cen/chr_chr1/marks.tsv"
        marks.parent.mkdir(parents=True)
        marks.write_text("start\tend\n1\t5\n")
        projected = (marks, self.source / "metadata/datasets.tsv",
                     self.source / "data/reference/ref.fa.fai")
        fasta = self.source / "data/reference/ref.fa"
        for source in (*projected, fasta):
            source.chmod(0o440)
        before = {p: p.read_bytes() for p in (*projected, fasta)}
        stage = self.root / "full"
        grt_app_package.build(self.source, stage, include_fasta=True)
        for source in projected:
            copy = stage / source.relative_to(self.source)
            self.assertFalse(source.samefile(copy))
            self.assertEqual(copy.read_bytes(), before[source])
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o640)
            copy.write_bytes(b"private projection\n")
        self.assertEqual(stat.S_IMODE((stage / fasta.relative_to(self.source)).stat().st_mode), 0o440)
        for source, content in before.items():
            self.assertEqual(source.read_bytes(), content)
            self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o440)

    def test_delivery_cli_checks_each_bundle_once_before_touching_staging(self):
        import lgz_app_package
        import lgz_contract
        frozen = REPO_ROOT / "tests/fixtures/grt_contract_v3/frozen_bridge_server.json"
        schema3 = self.root / "frozen"
        for name, contents in json.loads(frozen.read_text())["files"].items():
            target = schema3 / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
        for source in (self.source, schema3):
            staging = self.root / (source.name + "-staged")
            for flag in ("--include-fasta", "--no-fasta"):
                with self.subTest(source=source.name, flag=flag), mock.patch.object(
                    lgz_contract, "validate_contract", wraps=lgz_contract.validate_contract
                ) as check, mock.patch.object(sys, "argv", ["package", "--source", str(source),
                        "--staging", str(staging), flag]):
                    self.assertEqual(lgz_app_package.main(), 0)
                    check.assert_called_once_with(source)
            sentinel = staging / "previous-delivery"
            sentinel.write_text("unchanged")
            (source / "metadata/grt_stage_status.tsv").write_text("corrupt\n")
            with mock.patch.object(sys, "argv", ["package", "--source", str(source),
                    "--staging", str(staging), "--no-fasta"]), self.assertRaises(lgz_contract.ContractError):
                lgz_app_package.main()
            self.assertEqual(sentinel.read_text(), "unchanged")

    def test_post_lgz_gapfill_delivery_is_separate_and_content_bound(self):
        import post_lgz_degap as gapfill
        config = self.source / "metadata/degap_inputs.json"
        config.write_text('{"reads":["/private/reads.fq"]}')
        output = self.source / gapfill.OUTPUT
        output.parent.mkdir(parents=True)
        output.write_text(">chr1\nACGT\n")
        report = {"schema_version": 1, "input_signature": "test-input", "output_fasta": gapfill.OUTPUT,
                  "output_sha256": gapfill.digest(output), "lgz_unchanged": True,
                  "accepted_count": 1, "decisions": []}
        gapfill.atomic_json(self.source / gapfill.REPORT, report)
        gapfill.atomic_json(self.source / gapfill.CHECKPOINT, {"schema_version": 1,
            "signature": "test-input", "artifacts": {gapfill.OUTPUT: gapfill.digest(output),
                gapfill.REPORT: gapfill.digest(self.source / gapfill.REPORT)}})
        for full in (True, False):
            target = self.root / ("full-degap" if full else "light-degap")
            grt_app_package.build(self.source, target, include_fasta=full)
            delivered = json.loads((target / gapfill.REPORT).read_text())
            self.assertEqual(delivered["fasta_available"], full)
            self.assertEqual((target / gapfill.OUTPUT).exists(), full)
            self.assertFalse((target / "metadata/degap_inputs.json").exists())
            self.assertFalse((target / "degap").exists())
            self.assertNotIn("/private", (target / gapfill.REPORT).read_text())
        output.write_text(">stale\nT\n")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            grt_app_package.build(self.source, self.root / "invalid-degap", include_fasta=True)

    def test_annotation_provenance_is_kept_but_light_never_contains_library_fasta(self) -> None:
        library = self.source / "cen/library.fa"
        library.parent.mkdir(parents=True, exist_ok=True)
        library.write_text(">private_local_repeat\nACGTACGT\n")
        references = [f"{kind}/reference_marks/chr_Chr1.tsv" for kind in ("tel", "cen")]
        for relative in references:
            path = self.source / relative
            path.parent.mkdir(parents=True)
            path.write_text("reference_chr_name\nChr1\n")
        snapshot = self.source / "metadata/annotation_library_snapshot.json"
        snapshot.write_text(json.dumps({"schema_version": 1, "tel": [], "cen": [], "files": {}}))
        for include_fasta in (True, False):
            staging = self.root / ("with-fasta" if include_fasta else "light")
            grt_app_package.build(self.source, staging, include_fasta=include_fasta)
            self.assertEqual((staging / "metadata/annotation_library_snapshot.json").read_bytes(), snapshot.read_bytes())
            self.assertEqual((staging / "cen/library.fa").exists(), include_fasta)
            for relative in references:
                self.assertEqual((staging / relative).read_bytes(), (self.source / relative).read_bytes())
            if include_fasta:
                import lgz_app_package as pkg
                derived = self.root / "derived-light"
                pkg._derive_light(staging, derived, pkg._pair_inventory(staging))
                for relative in references:
                    self.assertEqual((derived / relative).read_bytes(), (self.source / relative).read_bytes())
            if not include_fasta:
                self.assertFalse(any(path.suffix.lower() in {".fa", ".fasta"} for path in staging.rglob("*")))

    def test_portable_app_packages_carry_only_the_incremental_import_policy(self):
        options = self.source / "metadata/prepare_options.tsv"
        policy = ["alignment_engine\tminimap2", "minimap_preset\tasm5", "skip_self\tfalse",
                  "tel_enabled\ttrue", "cen_enabled\ttrue"]
        expected = "key\tvalue\n" + "\n".join(policy) + "\n"
        options.write_text(expected + "private_input\t/work/private/input.fq\n")
        for full in (True, False):
            target = self.root / ("full-policy" if full else "light-policy")
            grt_app_package.build(self.source, target, include_fasta=full)
            self.assertEqual((target / "metadata/prepare_options.tsv").read_text(), expected)
        self.assertIn("private_input", options.read_text())

    def test_build_emits_display_contract_schema_three(self) -> None:
        staging = self.root / "staging"
        no_fasta_staging = self.root / "staging-no-fasta"

        grt_app_package.build(self.source, staging, include_fasta=True)
        grt_app_package.build(self.source, no_fasta_staging, include_fasta=False)

        with (staging / "metadata/package.tsv").open(newline="", encoding="utf-8") as handle:
            package = next(csv.DictReader(handle, delimiter="\t"))
        final_path = json.loads((staging / "metadata/grt_final_path.json").read_text(encoding="utf-8"))
        no_fasta_final_path = json.loads(
            (no_fasta_staging / "metadata/grt_final_path.json").read_text(encoding="utf-8")
        )
        manifest = json.loads(
            (staging / "metadata/grt_app_manifest.json").read_text(encoding="utf-8")
        )
        no_fasta_manifest = json.loads(
            (no_fasta_staging / "metadata/grt_app_manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(package["final_path_schema_version"], "3")
        self.assertEqual(final_path["schema_version"], "3")
        self.assertEqual(final_path["workflow"], "gpm_grt_app_precomputed_v2")
        self.assertIn("event_id", final_path["chromosomes"][0]["segments"][0])
        self.assertEqual(final_path["chromosomes"][0]["display_evidence"], [])
        self.assertEqual(no_fasta_final_path, final_path)
        self.assertEqual(no_fasta_manifest["final_path_sha256"], manifest["final_path_sha256"])

    def test_full_and_light_delivery_keep_output_bound_alignment_policy(self):
        paf=next((self.source/"runs").rglob("result.paf"))
        receipt={"schema":1,"status":"complete","scope":"initial_reference_asm10",
                 "policy":"automatic-ordinary-controller-v1","ordinary_selected_filter":"0.005",
                 "output_sha256":hashlib.sha256(paf.read_bytes()).hexdigest()}
        paf.with_suffix(".alignment.json").write_text(json.dumps(receipt))
        for full in (True,False):
            target=self.root/("full-policy" if full else "light-policy")
            grt_app_package.build(self.source,target,include_fasta=full)
            delivered=json.loads((target/"metadata/alignment_provenance.json").read_text())
            self.assertEqual(delivered["scope"],"recorded_initial_reference_alignments_only")
            self.assertEqual(delivered["alignments"],[{"result_paf":paf.relative_to(self.source).as_posix(),"policy":receipt}])
            self.assertEqual((target/paf.relative_to(self.source)).read_bytes(),paf.read_bytes())
            self.assertFalse(any(path.name=="native-attempt.json" for path in target.rglob("*")))

    def test_stale_or_failed_alignment_policy_refuses_delivery(self):
        paf=next((self.source/"runs").rglob("result.paf"))
        for changed in ({"output_sha256":"0"*64},{"status":"failed"}):
            receipt={"schema":1,"status":"complete","scope":"initial_reference_asm10","policy":"native_complete_unchanged",
                     "output_sha256":hashlib.sha256(paf.read_bytes()).hexdigest(),**changed}
            paf.with_suffix(".alignment.json").write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError,"does not bind"):
                grt_app_package.build(self.source,self.root/"stale-policy",include_fasta=False)

    def test_linked_alignment_policy_is_not_followed(self):
        paf=next((self.source/"runs").rglob("result.paf"));external=self.root/"external-policy.json";external.write_text("{}")
        paf.with_suffix(".alignment.json").symlink_to(external)
        with self.assertRaisesRegex(ValueError,"invalid/oversized"):
            grt_app_package.build(self.source,self.root/"linked-policy",include_fasta=False)
        self.assertEqual(external.read_text(),"{}")

    def test_legacy_delivery_without_policy_remains_compatible(self):
        target=self.root/"legacy-policy";grt_app_package.build(self.source,target,include_fasta=False)
        self.assertFalse((target/"metadata/alignment_provenance.json").exists())

    def _write_display_evidence_fixture(self):
        root = self.root / "evidence-source"
        metadata = root / "metadata"
        mummer = root / "grt/evidence/step3/mummer"
        refill = root / "grt/evidence/step3/refill/round1"
        metadata.mkdir(parents=True)
        shutil.copy2(self.source / "metadata/package.tsv", metadata / "package.tsv")
        mummer.mkdir(parents=True)
        refill.mkdir(parents=True)
        (metadata / "grt_events.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "event_id": "event-precursor",
                            "stage": "step3",
                            "chr": "Chr01",
                            "action": "delete",
                            "status": "superseded",
                            "evidence_ids": ["ev-mummer"],
                        },
                        separators=(",", ":"),
                    ),
                    json.dumps(
                        {
                            "event_id": "event-final",
                            "stage": "step3",
                            "chr": "Chr01",
                            "action": "refill",
                            "status": "accepted",
                            "evidence_ids": ["ev-local"],
                            "superseded_event_ids": ["event-precursor"],
                        },
                        separators=(",", ":"),
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (metadata / "grt_donor_members.tsv").write_text(
            "donor_set_id\tmember_id\tdataset_name\tcontig_name\tsource_start\tsource_end\torientation\tfasta_record_name\tsequence_sha256\n"
            "d0\tmember-1\tsupport\tdonor1\t1\t1000\t+\tgrt_member-1\thash\n",
            encoding="utf-8",
        )
        (metadata / "grt_q_segments.tsv").write_text(
            "q_version\tchr\tsegment_id\tsegment_kind\tq_start\tq_end\tdataset_name\tcontig_name\tsource_start\tsource_end\torientation\tsource_card_key\tevidence_ids_json\n"
            "q2\tChr01\tq2-primary\tsource\t1\t1000\tprimary\tprimary1\t1\t1000\t+\tprimary:primary1:Chr01:normal\t[]\n",
            encoding="utf-8",
        )
        (metadata / "grt_evidence_registry.tsv").write_text(
            "evidence_id\tevidence_type\tstatus\tq_version\tsource_dataset\tsource_contig\tpreset\traw_artifact_relpath\n"
            "ev-mummer\tmummer_structural_correction\tsuperseded\tq2\tsupport\tdonor1\tmummer-profile\tgrt/evidence/step3/mummer/result.coords\n"
            "ev-local\tcorrected_gap_flank_refill\taccepted\tq2\tsupport\tdonor1\tasm5\tgrt/evidence/step3/refill/round1/result.paf\n",
            encoding="utf-8",
        )
        (root / "grt/evidence/step3/correction_candidates.tsv").write_text(
            "candidate_id\tevent_id\tstage\tchr\tmember_id\tsource_dataset\tsource_contig\toutcome\tleft_line\tright_line\n"
            "correction-1\tevent-precursor\tstep3\tChr01\tmember-1\tsupport\tdonor1\taccepted\t10\t11\n",
            encoding="utf-8",
        )
        (root / "grt/evidence/step3/refill_candidates.tsv").write_text(
            "candidate_id\tevent_id\tstage\tchr\tobject_id\tmember_id\tsource_dataset\tsource_contig\toutcome\tleft_line\tright_line\n"
            "refill-1\tevent-final\tstep3\tChr01\tgap-1\tmember-1\tsupport\tdonor1\taccepted\t1\t2\n",
            encoding="utf-8",
        )
        (mummer / "alignments.tsv").write_text(
            "stage\tchr\tline_number\tmember_id\tsource_dataset\tsource_contig\tref_start\tref_end\tquery_start\tquery_end\torientation\tidentity\n"
            "step3\tChr01\t10\tmember-1\tsupport\tdonor1\t401\t500\t221\t320\t+\t0.999\n"
            "step3\tChr01\t11\tmember-1\tsupport\tdonor1\t501\t600\t401\t500\t+\t0.998\n",
            encoding="utf-8",
        )
        (refill / "result.paf").write_text(
            "flank__gap-1__L\t100\t20\t100\t+\tgrt_member-1\t1000\t420\t500\t79\t81\t60\n"
            "flank__gap-1__R\t100\t0\t90\t+\tgrt_member-1\t1000\t510\t600\t88\t91\t60\n",
            encoding="utf-8",
        )
        final_path = {
            "chromosomes": [
                {
                    "chr": "Chr01",
                    "segments": [
                        {
                            "segment_id": "left",
                            "kind": "source",
                            "source": {
                                "dataset": "primary",
                                "contig": "primary1",
                                "start": 1,
                                "end": 320,
                                "orientation": "+",
                            },
                        },
                        {
                            "segment_id": "patch",
                            "kind": "patch",
                            "event_id": "event-final",
                            "source": {
                                "dataset": "support",
                                "contig": "donor1",
                                "start": 501,
                                "end": 510,
                                "orientation": "+",
                            },
                        },
                        {
                            "segment_id": "right",
                            "kind": "source",
                            "source": {
                                "dataset": "primary",
                                "contig": "primary1",
                                "start": 501,
                                "end": 1000,
                                "orientation": "+",
                            },
                        },
                    ],
                }
            ]
        }
        source_lengths = {("primary", "primary1"): 1000, ("support", "donor1"): 1000}
        cards = {
            ("primary", "primary1", "Chr01"),
            ("support", "donor1", "Chr01"),
        }

        return root, final_path, source_lengths, cards

    def test_delivery_carries_reference_segments_when_prepare_wrote_them(self) -> None:
        staging = self.root / "staging"
        no_fasta_staging = self.root / "staging-no-fasta"
        segments = (
            "reference_chr_name\tsegment_order\tsegment_start_bp\tsegment_end_bp\n"
            "Chr1\t1\t1\t10\nChr1\t2\t21\t40\n"
        )
        for mode_root in (self.source,):
            (mode_root / "metadata/reference_segments.tsv").write_text(segments, encoding="utf-8")

        grt_app_package.build(self.source, staging, include_fasta=True)
        grt_app_package.build(self.source, no_fasta_staging, include_fasta=False)

        for target in (staging, no_fasta_staging):
            shipped = target / "metadata/reference_segments.tsv"
            self.assertTrue(shipped.is_file(), f"{target} must carry reference segments")
            self.assertEqual(shipped.read_text(encoding="utf-8"), segments)

    def test_delivery_stays_buildable_without_reference_segments(self) -> None:
        staging = self.root / "staging"
        (self.source / "metadata/reference_segments.tsv").unlink(missing_ok=True)

        grt_app_package.build(self.source, staging, include_fasta=True)

        self.assertFalse((staging / "metadata/reference_segments.tsv").exists())

    def test_projects_only_selected_mummer_and_local_flank_rows(self) -> None:
        fixture = self._write_display_evidence_fixture()
        projected = build_display_evidence(*fixture)["Chr01"]

        self.assertEqual(len(projected), 4)
        self.assertEqual({row["tool"] for row in projected}, {"mummer", "minimap2"})
        self.assertEqual({row["role"] for row in projected}, {"left_anchor", "right_anchor"})
        local_left = next(
            row for row in projected if row["tool"] == "minimap2" and row["role"] == "left_anchor"
        )
        self.assertEqual(local_left["source"]["start"], 421)
        self.assertEqual(local_left["target"], {
            "dataset": "primary",
            "contig": "primary1",
            "start": 241,
            "end": 320,
            "orientation": "+",
        })
        mummer_left = next(
            row for row in projected if row["tool"] == "mummer" and row["role"] == "left_anchor"
        )
        self.assertEqual(mummer_left["association"], "supporting_precursor")
        self.assertEqual(mummer_left["target"]["start"], 221)

    def test_omits_unrenderable_superseded_precursor_but_keeps_accepted_evidence(self) -> None:
        root, final_path, source_lengths, cards = self._write_display_evidence_fixture()
        members = root / "metadata/grt_donor_members.tsv"
        members.write_text(
            members.read_text(encoding="utf-8")
            + "d0\tmember-precursor\tsupport\tprecursor\t1\t1000\t+\tgrt_member-precursor\thash2\n",
            encoding="utf-8",
        )
        corrections = root / "grt/evidence/step3/correction_candidates.tsv"
        corrections.write_text(
            corrections.read_text(encoding="utf-8").replace(
                "member-1\tsupport\tdonor1", "member-precursor\tsupport\tprecursor"
            ),
            encoding="utf-8",
        )
        alignments = root / "grt/evidence/step3/mummer/alignments.tsv"
        alignments.write_text(
            alignments.read_text(encoding="utf-8").replace(
                "member-1\tsupport\tdonor1", "member-precursor\tsupport\tprecursor"
            ),
            encoding="utf-8",
        )
        registry = root / "metadata/grt_evidence_registry.tsv"
        registry.write_text(
            registry.read_text(encoding="utf-8").replace(
                "ev-mummer\tmummer_structural_correction\tsuperseded\tq2\tsupport\tdonor1",
                "ev-mummer\tmummer_structural_correction\tsuperseded\tq2\tsupport\tprecursor",
            ),
            encoding="utf-8",
        )
        source_lengths[("support", "precursor")] = 1000
        cards.add(("support", "precursor", "Chr02"))

        projected = build_display_evidence(
            root, final_path, source_lengths, cards
        )["Chr01"]

        self.assertEqual(len(projected), 2)
        self.assertEqual({row["association"] for row in projected}, {"accepted"})
        self.assertEqual({row["tool"] for row in projected}, {"minimap2"})

    def test_accepted_display_evidence_still_requires_endpoint_cards(self) -> None:
        root, final_path, source_lengths, cards = self._write_display_evidence_fixture()
        cards.remove(("support", "donor1", "Chr01"))

        with self.assertRaisesRegex(
            ValueError,
            "has no App display source card for support:donor1:Chr01",
        ):
            build_display_evidence(root, final_path, source_lengths, cards)

    def test_display_evidence_selects_accepted_candidate_regardless_of_row_order(self) -> None:
        fixture = self._write_display_evidence_fixture()
        root = fixture[0]
        expected = build_display_evidence(*fixture)
        for filename in ("correction_candidates.tsv", "refill_candidates.tsv"):
            path = root / "grt/evidence/step3" / filename
            original = path.read_text(encoding="utf-8")
            header, accepted = original.splitlines()
            rejected = accepted.replace("\taccepted\t", "\trejected\t").replace(
                "\tmember-1\t", "\tunknown-rejected-member\t"
            )
            for rows in ((accepted, rejected), (rejected, accepted), (rejected, accepted, rejected)):
                with self.subTest(filename=filename, rows=rows):
                    path.write_text("\n".join((header, *rows)) + "\n", encoding="utf-8")
                    self.assertEqual(build_display_evidence(*fixture), expected)
            path.write_text(original, encoding="utf-8")

    def test_display_evidence_rejects_missing_or_ambiguous_accepted_candidate(self) -> None:
        fixture = self._write_display_evidence_fixture()
        root = fixture[0]
        for filename in ("correction_candidates.tsv", "refill_candidates.tsv"):
            path = root / "grt/evidence/step3" / filename
            original = path.read_text(encoding="utf-8")
            header, accepted = original.splitlines()
            with self.subTest(filename=filename, case="rejected_only"):
                path.write_text(original.replace("\taccepted\t", "\trejected\t"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "lacks an accepted"):
                    build_display_evidence(*fixture)
            with self.subTest(filename=filename, case="ambiguous"):
                path.write_text("\n".join((header, accepted, accepted)) + "\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "multiple accepted candidates"):
                    build_display_evidence(*fixture)
            path.write_text(original, encoding="utf-8")

    def test_build_rejects_final_path_source_without_display_card(self) -> None:
        assignments = self.source / "metadata/chr_assignments.tsv"
        with assignments.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            rows = [row for row in reader if row["dataset_name"] != "primary"]
            fieldnames = list(reader.fieldnames or [])
        with assignments.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

        with self.assertRaisesRegex(ValueError, "no App display source card for primary:primary1:Chr01"):
            grt_app_package.build(self.source, self.root / "staging", include_fasta=False)

    def test_build_rejects_invalid_display_source_interval(self) -> None:
        final_path_file = self.source / "metadata/grt_final_path.json"
        payload = json.loads(final_path_file.read_text(encoding="utf-8"))
        payload["chromosomes"][0]["segments"][0]["source"]["end"] = 5
        final_path_file.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="",
        )

        with self.assertRaisesRegex(ValueError, "invalid App source interval"):
            grt_app_package.build(self.source, self.root / "staging", include_fasta=False)


if __name__ == "__main__":
    unittest.main()
