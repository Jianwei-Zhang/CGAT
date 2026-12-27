#!/usr/bin/env python3

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import os
import sys
import tempfile
import unittest
from unittest.mock import patch as verify_env
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
from server.tools.lgz_core.repair_common import PATCH_CUT_POLICY, STEP1_CONTROLLER
from server.tools.lgz_core.structural_support import POLICY as REPAIR_POLICY
from server.tools.lgz_core.stage_io import STEP1_BACKLINK_VERSION
from server.tools.lgz_core.stage_alignment import REFILL_ADMISSION, REFILL_RANKING
from server.tools.run_outer_checkpoints import OuterCheckpointManager
from server.tools.run_orchestration import OrchestrationContractError, validate_paf


PAF_LINE = "query\t10\t0\t10\t+\ttarget\t12\t1\t11\t10\t10\t60\tcg:Z:10M\n"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class OuterCheckpointTests(unittest.TestCase):
    def test_reference_only_scans_and_header_only_cen_are_checkpointed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = OuterCheckpointManager(root)
            run = root / "runs/chr_X"
            write(root / "cen/reference.tsv", "chr_name\nY\n")
            outputs = []
            for kind in ("tel", "cen"):
                write(run / f"{kind}_scan/command.sh", f"python3 /tools/{kind}_scan.py --reference-fasta ref.fa\n")
                outputs.append(root / f"{kind}/reference_marks/chr_X.tsv")
            self.assertCountEqual(manager._chromosome_output_paths("X"), outputs)
            self.assertEqual(manager._chromosome_output_paths("X", alignment_only=True), [])
            write(root / "cen/reference.tsv", "chr_name\n*\n")
            self.assertCountEqual(manager._chromosome_output_paths("X"), outputs + [run / "cen_scan/reference.coords.tsv"])

    @staticmethod
    def _current_repair_payload(stage: str, *, include_backlink: bool = True) -> dict[str, object]:
        if stage == "step1":
            payload: dict[str, object] = {
                "fallback_parameters": {
                    "controller": STEP1_CONTROLLER,
                    "composer": "single_working_axis_v1",
                    "source_structural_support": REPAIR_POLICY,
                },
                "validation_parameters": {"cut_policy": PATCH_CUT_POLICY},
            }
            if include_backlink:
                payload["applied_candidate_backlink_version"] = STEP1_BACKLINK_VERSION
            return payload
        return {
            "correction_parameters": {"source_structural_support": REPAIR_POLICY},
            "refill_parameters": {"admission": REFILL_ADMISSION, "ranking": REFILL_RANKING},
        }

    def test_pre_audit_decisions_cannot_resume_as_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = OuterCheckpointManager(root)
            for stage in ('step1', 'step2'):
                payload = self._current_repair_payload(stage)
                write(root / f'grt/checkpoints/{stage}.json', json.dumps(dict(fingerprint_payload=payload, output_hashes={})))
            manager.record_lgz_outputs('grt_step12')
            self.assertTrue(manager.fast_validate('grt_step12')[0])
            path = manager.checkpoint_path('grt_step12')
            current = json.loads(path.read_bytes())
            for stage in ('step1', 'step2'):
                write(path, json.dumps({**current, stage+'_decision_policy': 'repair_decisions_v17'}))
                valid, reason = manager.fast_validate('grt_step12')
                self.assertFalse(valid)
                self.assertIn(stage+' repair decision policy differs', reason)

    def test_step1_mode_change_invalidates_fast_resume_without_invalidating_prepare(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = OuterCheckpointManager(root)
            for stage, unit, payload in [('step1', 'grt_step1', {**self._current_repair_payload('step1'),
                                                                   'assignment_policy': {'policy': 'test'},
                                                                   'stage0_dovetail': 'disabled'}),
                                         ('donor_freeze', 'lgz_prepare', {})]:
                write(root / f'grt/checkpoints/{stage}.json', json.dumps(dict(fingerprint_payload=payload, output_hashes={})))
                manager.record_lgz_outputs(unit)
            with mock.patch.dict(os.environ, GPM_LGZ_STAGE0_DOVETAIL='0'):
                self.assertTrue(manager.fast_validate('grt_step1')[0])
            with mock.patch.dict(os.environ, GPM_LGZ_STAGE0_DOVETAIL='1'):
                self.assertFalse(manager.fast_validate('grt_step1')[0])
                self.assertTrue(manager.fast_validate('lgz_prepare')[0])

    def test_backlink_version_is_required_on_the_outer_combined_step12_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = OuterCheckpointManager(root)
            for stage in ('step1', 'step2'):
                payload = self._current_repair_payload(stage)
                write(root / f'grt/checkpoints/{stage}.json', json.dumps(dict(fingerprint_payload=payload, output_hashes={})))
            manager.record_lgz_outputs('grt_step12')
            self.assertTrue(manager.fast_validate('grt_step12')[0])
            path = manager.checkpoint_path('grt_step12')
            receipt = json.loads(path.read_bytes())
            del receipt['applied_candidate_backlink_version']  # actual pre-upgrade outer format
            write(path, json.dumps(receipt))
            self.assertFalse(manager.fast_validate('grt_step12')[0])

    def test_precise_alignment_rejects_missing_or_inconsistent_cigar(self):
        with tempfile.TemporaryDirectory() as temporary:
            paf = Path(temporary) / "result.paf"
            for invalid in [PAF_LINE.replace("\tcg:Z:10M", ""), PAF_LINE.replace("10M", "9M"), PAF_LINE.replace("10M", "5M0I5M")]:
                write(paf, invalid)
                with self.assertRaises(OrchestrationContractError):
                    validate_paf(paf, require_cigar=True)
            write(paf, PAF_LINE)
            self.assertEqual(validate_paf(paf, require_cigar=True).record_count, 1)

    def make_server(self, root: Path) -> tuple[Path, Path]:
        server = root / "gpm_server"
        fake_bin = root / "bin"
        minimap2 = fake_bin / "minimap2"
        write(minimap2, "#!/usr/bin/env bash\necho minimap2-fixture\n")
        minimap2.chmod(0o755)

        write(server / "data/reference/ref.fa", ">target\nAAAAAAAAAAAA\n")
        write(server / "data/reference/ref.fa.fai", "target\t12\t8\t12\t13\n")
        write(server / "data/datasets/ds.fa", ">query\nAAAAAAAAAA\n")
        write(server / "data/datasets/ds.fa.fai", "query\t10\t7\t10\t11\n")
        write(
            server / "metadata/reference.tsv",
            "reference_name\tfasta_relpath\tfai_relpath\n"
            "ref\tdata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
        )
        write(
            server / "metadata/datasets.tsv",
            "dataset_name\tassembler\tassembler_version\tfasta_relpath\tfai_relpath\tself_alignment_available\n"
            "ds\tds\t\tdata/datasets/ds.fa\tdata/datasets/ds.fa.fai\ttrue\n",
        )
        write(
            server / "metadata/package.tsv",
            "schema_version\tchr_assignment_min_coverage_percent\tself_alignment_scope\n"
            "fixture\t70\tall\n",
        )
        write(
            server / "metadata/prepare_options.tsv",
            "key\tvalue\n"
            "alignment_engine\tminimap2\n"
            "threads\t8\n"
            "minimap_preset\tasm10\n"
            "chr_assignment_min_coverage_percent\t70\n"
            "skip_self\tfalse\n"
            "tel_enabled\tfalse\n"
            "cen_enabled\tfalse\n",
        )
        write(server / ".prepare_lib/tools/track_member_order.py", "# fixture\n")

        write(server / "runs/ds_vs_ref/command.sh", "#!/usr/bin/env bash\n# ref\n")
        write(server / "runs/ds_vs_ref/result.paf", PAF_LINE)
        write(server / "runs/ds_vs_ref/tool_version.txt", "minimap2-fixture\n")

        write(server / "assign_chr_groups.sh", "#!/usr/bin/env bash\n# assign\n")
        write(server / "metadata/chr_assignments.tsv", "dataset_name\tseq_name\nds\tquery\n")
        write(server / "metadata/track_member_orders.tsv", "track_id\tmember_id\nt\tm\n")
        write(
            server / "metadata/source_seq_locator.tsv",
            "dataset_name\tseq_name\tfasta_relpath\nds\tquery\tdata/partitions/chr/Chr1/ds.fa\n",
        )
        write(
            server / "metadata/source_seq_n_regions.tsv",
            "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n",
        )
        write(
            server / "metadata/reference_chr_locator.tsv",
            "reference_chr_name\tfasta_relpath\nChr1\tdata/reference/chrs/Chr1.fa\n",
        )
        write(server / "data/reference/chrs/Chr1.fa", ">Chr1\nAAAAAAAAAAAA\n")
        write(server / "data/partitions/chr/Chr1/ds.fa", ">query\nAAAAAAAAAA\n")

        write(server / "runs/chr_Chr1/command.sh", "#!/usr/bin/env bash\nbash ./generated_command.sh\n")
        write(
            server / "runs/chr_Chr1/generated_command.sh",
            "#!/usr/bin/env bash\nbash ./ds_vs_self/command.sh\n",
        )
        write(server / "runs/chr_Chr1/datasets/ds.fa", ">query\nAAAAAAAAAA\n")
        write(server / "runs/chr_Chr1/ds_vs_self/command.sh", "#!/usr/bin/env bash\n# self\n")
        write(server / "runs/chr_Chr1/ds_vs_self/self_target.fa", ">gpm_pair_000000001a\nAAAAAAAAAA\n")
        write(server / "runs/chr_Chr1/ds_vs_self/self_query.fa", ">gpm_pair_000000001b\nAAAAAAAAAA\n")
        write(
            server / "runs/chr_Chr1/ds_vs_self/self_name_map.tsv",
            "gpm_pair_000000001a\tquery\ngpm_pair_000000001b\tquery\n",
        )
        write(server / "runs/chr_Chr1/ds_vs_self/restore_self_paf.py", "# restore fixture\n")
        write(server / "runs/chr_Chr1/ds_vs_self/result.paf", PAF_LINE)
        return server, fake_bin

    def path_environment(self, fake_bin: Path) -> dict[str, str]:
        return {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

    def write_grt_stage(self, server: Path, stage: str) -> dict[str, str]:
        output_relpath = f"grt/evidence/{stage}/result.txt"
        output = server / output_relpath
        write(output, f"{stage}\n")
        checkpoint_relpath = f"grt/checkpoints/{stage}.json"
        checkpoint = server / checkpoint_relpath
        write(
            checkpoint,
            json.dumps(
                {
                    "workflow": "gpm_grt_precomputed_v2",
                    "stage": stage,
                    "status": "success",
                    "input_fingerprint": f"input-{stage}",
                    "fingerprint_payload": (
                        self._current_repair_payload(stage, include_backlink=False)
                        if stage in ("step1", "step2")
                        else {}
                    ),
                    "output_hashes": {
                        output_relpath: hashlib.sha256(output.read_bytes()).hexdigest()
                    },
                },
                sort_keys=True,
            )
            + "\n",
        )
        return {
            "stage": stage,
            "q_input_version": "q0",
            "q_input_sha256": "a" * 64,
            "q_output_version": "q1",
            "q_output_sha256": "b" * 64,
            "donor_set_id": "donor",
            "status": "success",
            "checkpoint_relpath": checkpoint_relpath,
            "checkpoint_sha256": hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
        }

    def test_public_q0_entrypoint_uses_layout_path_and_same_command_identity(self):
        """Actual q0 CLI with controlled leaf output, for both physical layouts."""
        from server.tools.workspace_layout import initialize_workspace
        for numbered in (False, True):
            with self.subTest(numbered=numbered), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                old, fake_bin = self.make_server(directory)
                write(old / "runs/chr_Chr1/q0_command.sh", "#!/bin/bash\n# controlled q0 wrapper\n")
                write(old / "runs/chr_Chr1/q0_generated_command.sh", "#!/bin/bash\nbash ./ds_vs_self/command.sh\n")
                write(old / "runs/chr_Chr1/q0_alignment_tasks.json", '{"tasks":[]}\n')
                server, command = old, "runs/chr_Chr1/q0_command.sh"
                if numbered:
                    server = directory / "numbered"
                    layout = initialize_workspace(server)
                    for path in old.rglob("*"):
                        if path.is_file():
                            target = layout.path(path.relative_to(old).as_posix())
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(path, target)
                    command = layout.relative(command)
                with mock.patch.dict(os.environ, self.path_environment(fake_bin)):
                    manager = OuterCheckpointManager(server)
                    before = manager.prepare("q0_chr:Chr1", command)
                    alias = manager.prepare("q0_chr:Chr1", "runs/chr_Chr1/q0_command.sh")
                    self.assertEqual(before.input_fingerprint, alias.input_fingerprint)
                    ran = subprocess.run([sys.executable, "-B", str(Path(__file__).parents[1] / "tools/run_outer_checkpoints.py"),
                                          "--server-dir", str(server), "--run-q0-chr", "Chr1"],
                                         capture_output=True, text=True, timeout=30)
                    self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                    self.assertEqual(manager.validate(before)[0], True)
                    self.assertEqual(json.loads(before.path.read_text())["input_payload"]["command_relpath"], command)
                if numbered:
                    self.assertFalse((server / "runs").exists())

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_reference_checkpoint_reuses_valid_empty_paf_and_rejects_corruption(self):
        with tempfile.TemporaryDirectory() as temporary:
            server, fake_bin = self.make_server(Path(temporary))
            result_path = server / "runs/ds_vs_ref/result.paf"
            result_path.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, self.path_environment(fake_bin)):
                manager = OuterCheckpointManager(server)
                prepared = manager.prepare("ref:ds", "runs/ds_vs_ref/command.sh")
                self.assertIsNotNone(prepared)
                assert prepared is not None
                self.assertFalse(manager.validate(prepared)[0])
                checkpoint_path = manager.commit(prepared)
                self.assertTrue(manager.validate(prepared)[0])
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                result = next(
                    output
                    for output in checkpoint["outputs"]
                    if output["path"] == "runs/ds_vs_ref/result.paf"
                )
                self.assertEqual(result["size"], 0)

                result_path.write_text("malformed\n", encoding="utf-8")
                valid, reason = manager.validate(prepared)
                self.assertFalse(valid)
                self.assertIn("PAF line 1", reason)

    def test_reference_fingerprint_tracks_fasta_options_command_and_tool(self):
        mutations = {
            "source FASTA": lambda server, fake_bin: write(
                server / "data/datasets/ds.fa", ">query\nCCCCCCCCCC\n"
            ),
            "prepared threads": lambda server, fake_bin: write(
                server / "metadata/prepare_options.tsv",
                (server / "metadata/prepare_options.tsv")
                .read_text(encoding="utf-8")
                .replace("threads\t8", "threads\t16"),
            ),
            "command bytes": lambda server, fake_bin: write(
                server / "runs/ds_vs_ref/command.sh",
                "#!/usr/bin/env bash\n# changed\n",
            ),
            "tool binary": lambda server, fake_bin: write(
                fake_bin / "minimap2",
                "#!/usr/bin/env bash\necho changed-minimap2-fixture\n",
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary:
                server, fake_bin = self.make_server(Path(temporary))
                with mock.patch.dict(os.environ, self.path_environment(fake_bin)):
                    manager = OuterCheckpointManager(server)
                    prepared = manager.prepare("ref:ds", "runs/ds_vs_ref/command.sh")
                    assert prepared is not None
                    manager.commit(prepared)
                    mutate(server, fake_bin)
                    changed_manager = OuterCheckpointManager(server)
                    changed = changed_manager.prepare("ref:ds", "runs/ds_vs_ref/command.sh")
                    assert changed is not None
                    self.assertNotEqual(prepared.input_fingerprint, changed.input_fingerprint)
                    self.assertFalse(changed_manager.validate(changed)[0])

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_reference_scan_input_and_output_invalidate_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            server, fake_bin = self.make_server(Path(temporary))
            with mock.patch.dict(os.environ, self.path_environment(fake_bin)):
                manager = OuterCheckpointManager(server)
                fasta = server / "data/reference/chrs/Chr1.fa"
                marks = server / "tel/reference_marks/chr_Chr1.tsv"
                write(server / "runs/chr_Chr1/tel_scan/command.sh", f"python3 /tools/tel_scan.py --reference-fasta {fasta}\n")
                write(marks, "rule_id\treference_chr_name\n")
                prepared = manager.prepare("chr:Chr1", "runs/chr_Chr1/command.sh")
                manager.commit(prepared)
                self.assertTrue(manager.validate(prepared)[0])
                write(fasta, ">Chr1\nTTTTTTTTTTTT\n")
                changed = manager.prepare("chr:Chr1", "runs/chr_Chr1/command.sh")
                self.assertFalse(manager.validate(changed)[0])
                marks.unlink()
                self.assertFalse(manager.validate(prepared)[0])

    def test_assignment_and_chromosome_output_manifests_are_hash_validated(self):
        with tempfile.TemporaryDirectory() as temporary:
            server, fake_bin = self.make_server(Path(temporary))
            with mock.patch.dict(os.environ, self.path_environment(fake_bin)):
                manager = OuterCheckpointManager(server)
                write(server / "runs/chr_dataset_vs_ref/result.paf", PAF_LINE)
                assignment = manager.prepare("assign", "assign_chr_groups.sh")
                assert assignment is not None
                manager.commit(assignment)
                self.assertTrue(manager.validate(assignment)[0])

                self_map = server / "runs/chr_Chr1/ds_vs_self/self_name_map.tsv"
                original_map = self_map.read_text(encoding="utf-8")
                self_map.write_text(original_map + "changed\tchanged\n", encoding="utf-8")
                self.assertFalse(manager.validate(assignment)[0])
                self_map.write_text(original_map, encoding="utf-8")
                self.assertTrue(manager.validate(assignment)[0])

                assignment_output = server / "metadata/track_member_orders.tsv"
                assignment_output.write_text(
                    assignment_output.read_text(encoding="utf-8") + "t\tchanged\n",
                    encoding="utf-8",
                )
                self.assertFalse(manager.validate(assignment)[0])

                chromosome = manager.prepare("chr:Chr1", "runs/chr_Chr1/command.sh")
                assert chromosome is not None
                chromosome_result = server / "runs/chr_Chr1/ds_vs_self/result.paf"
                chromosome_result.write_text("", encoding="utf-8")
                manager.commit(chromosome)
                self.assertTrue(manager.validate(chromosome)[0])

                chromosome_result.write_text(PAF_LINE, encoding="utf-8")
                self.assertFalse(manager.validate(chromosome)[0])

    def test_explicit_empty_annotation_plan_does_not_read_fasta_inputs(self):
        from server.tools.alignment_tasks import write_manifest

        with tempfile.TemporaryDirectory() as temporary:
            server, _fake_bin = self.make_server(Path(temporary))
            run = server / "runs/chr_Chr1"
            write(run / "q0_command.sh", "#!/usr/bin/env bash\n")
            write(run / "q0_alignment_inputs.json", json.dumps({"version": 1, "chromosome": "Chr1", "alignments": []}))
            write(run / "generated_command.sh", "# no annotation jobs\n")
            manifest = run / "alignment_tasks.json"
            write_manifest(manifest, server, [], checkpoint_without_tasks=True)
            manager = OuterCheckpointManager(server)
            def prepare():
                return manager.prepare("chr:Chr1", "runs/chr_Chr1/command.sh")

            original_open = Path.open
            def guard_open(path, *args, **kwargs):
                if path.suffix == ".fa":
                    raise AssertionError(f"empty annotation unit read FASTA: {path}")
                return original_open(path, *args, **kwargs)

            with mock.patch.object(Path, "open", guard_open), mock.patch.object(
                    Path, "rglob", side_effect=AssertionError("unexpected recursive scan")):
                empty = prepare()
                self.assertEqual(empty.kind, "chromosome_annotation_no_work")
                manager.commit(empty, expect_no_outputs=True)
            write(run / "datasets/ds.fa", ">changed\nACGT\n")
            with mock.patch.object(Path, "open", guard_open):
                self.assertTrue(manager.validate(prepare())[0])

            scan = run / "tel_scan/command.sh"
            write(scan, "# fixture\n")
            write_manifest(manifest, server, [(scan, 1, 0)])
            active = prepare()
            self.assertEqual(active.kind, "chromosome_local")
            self.assertFalse(manager.validate(active)[0])
            output = server / "tel/chr_Chr1/ds.tsv"
            write(output, "original\n")
            manager.commit(active)
            write(output, "changed\n")
            self.assertFalse(manager.validate(active)[0])

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_grt_stage_mapping_requires_checkpoint_status_and_output_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            server, _fake_bin = self.make_server(Path(temporary))
            rows = [
                self.write_grt_stage(server, stage)
                for stage in ("step1", "step2")
            ]
            fields = list(rows[0])
            write(
                server / "metadata/grt_stage_status.tsv",
                "\t".join(fields)
                + "\n"
                + "".join("\t".join(row[field] for field in fields) + "\n" for row in rows),
            )
            manager = OuterCheckpointManager(server)
            valid, reason = manager.validate_grt_unit("grt_step12")
            self.assertTrue(valid, reason)

            (server / "grt/evidence/step2/result.txt").write_text(
                "corrupt\n", encoding="utf-8"
            )
            valid, reason = manager.validate_grt_unit("grt_step12")
            self.assertFalse(valid)
            self.assertIn("output hash changed", reason)

    def test_evidence_and_package_completion_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            server, _fake_bin = self.make_server(Path(temporary))
            summary = {
                "workflow": "gpm_grt_precomputed_v2",
                "schema_version": "2",
                "q0_sha256": "a" * 64,
                "q4_sha256": "b" * 64,
            }
            write(server / "metadata/grt_contract_summary.json", json.dumps(summary) + "\n")
            write(server / "metadata/grt_used_contigs.tsv", "source_card_key\n")
            write(server / "metadata/grt_final_path.json", "{}\n")
            write(server / "grt/q/q3.fa", ">Chr1\nA\n")
            manager = OuterCheckpointManager(server)
            with mock.patch(
                "server.tools.run_outer_checkpoints.validate_contract",
                return_value=summary,
            ):
                self.assertTrue(manager.validate_evidence()[0])
                recorded = {**summary, "q4_sha256": "c" * 64}
                write(
                    server / "metadata/grt_contract_summary.json",
                    json.dumps(recorded) + "\n",
                )
                self.assertFalse(manager.validate_evidence()[0])

            self.assertFalse(manager.validate_package("full")[0])
            full_staging = server.parent / f".{server.name}.delivery-staging/full/{server.name}"
            write(full_staging / "metadata/package.tsv", "key\tvalue\n")
            self.assertTrue(manager.validate_package("full")[0])
            (full_staging / "report").mkdir()
            self.assertFalse(manager.validate_package("full")[0])
            light_staging = server.parent / f".{server.name}.delivery-staging/light/{server.name}"
            light_staging.mkdir(parents=True)
            self.assertFalse(manager.validate_package("light")[0])


if __name__ == "__main__":
    unittest.main()
