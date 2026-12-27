#!/usr/bin/env python3

"""Hash-validated outer checkpoints for non-LGZ Server execution units."""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


import csv

try:
    from runtime_verification import FAST_STAT_MIN_BYTES, strict_verify, output_header, stat_identity
except ModuleNotFoundError:
    from .runtime_verification import FAST_STAT_MIN_BYTES, strict_verify, output_header, stat_identity
import json
import os
import shlex
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:
    from alignment_tasks import load_task_plan
    from delivery_archive import validate_delivery_staging
    from lgz_contract import ContractError, validate_contract
    from lgz_core.contract.step1_ledger import (
        validate_step1_ledger, validate_step2_receipt, current_decision_policy, REPAIR_POLICY,
    )
    from lgz_core.contract.schema import DEFAULT_SCHEMA_PATH
    from lgz_core.contract.validation_pass import signature as validation_signature, write_handoff
    from lgz_core.donor_assignment_policy import LOCUS_POLICY, SCOPE_POLICY, locality_snapshot
    from lgz_core.reference_locality import KERNEL as LOCALITY_KERNEL
    from lgz_core.stage_io import (
        atomic_write_json as write_evidence_summary, stage0_mode, DOVETAIL_COMPETITION, STEP1_BACKLINK_VERSION,
    )
    from run_orchestration import (
        CHECKPOINT_SCHEMA_VERSION,
        EXECUTION_ENGINE_VERSION,
        LGZ_PREPARE_IDS,
        OrchestrationContractError,
        atomic_write_json,
        file_identity,
        fingerprint,
        sha256_file,
        paf_file_identity,
    )
except ModuleNotFoundError:  # Imported as server.tools.run_outer_checkpoints.
    from .alignment_tasks import load_task_plan
    from .delivery_archive import validate_delivery_staging
    from .lgz_contract import ContractError, validate_contract
    from .lgz_core.contract.step1_ledger import (
        validate_step1_ledger, validate_step2_receipt, current_decision_policy, REPAIR_POLICY,
    )
    from .lgz_core.contract.schema import DEFAULT_SCHEMA_PATH
    from .lgz_core.contract.validation_pass import signature as validation_signature, write_handoff
    from .lgz_core.donor_assignment_policy import LOCUS_POLICY, SCOPE_POLICY, locality_snapshot
    from .lgz_core.reference_locality import KERNEL as LOCALITY_KERNEL
    from .lgz_core.stage_io import (
        atomic_write_json as write_evidence_summary, stage0_mode, DOVETAIL_COMPETITION, STEP1_BACKLINK_VERSION,
    )
    from .run_orchestration import (
        CHECKPOINT_SCHEMA_VERSION,
        EXECUTION_ENGINE_VERSION,
        LGZ_PREPARE_IDS,
        OrchestrationContractError,
        atomic_write_json,
        file_identity,
        fingerprint,
        sha256_file,
        paf_file_identity,
    )


WORKFLOW = "gpm_run_outer_v1"
LGZ_WORKFLOW = "gpm_grt_precomputed_v2"
LGZ_STAGE_MAP = {
    **dict.fromkeys(LGZ_PREPARE_IDS, ("donor_freeze",)),
    "grt_step1": ("step1",),
    "grt_step2": ("step2",),
    "grt_step12": ("step1", "step2"),
    "grt_step3": ("step3", "finalize"),
}


@dataclass(frozen=True)
class DeclaredInput:
    path: Path
    link_stat: tuple
    realpath: Path
    target_stat: tuple

    @classmethod
    def capture(cls, path):
        try:
            return cls(path, stat_identity(path.lstat()), path.resolve(strict=True), stat_identity(path.stat()))
        except (OSError, RuntimeError) as exc:
            raise OrchestrationContractError(f"q0 alignment inputs changed during execution: {path}") from exc


@dataclass(frozen=True)
class PreparedOuterCheckpoint:
    unit_id: str
    kind: str
    path: Path
    input_payload: dict[str, object]
    input_fingerprint: str
    # Transient prepare-to-commit seals. Do not change published fingerprints.
    declared_inputs: tuple[DeclaredInput, ...] = ()


class OuterCheckpointManager:
    def __init__(self, server_dir: Path):
        self.server_dir = server_dir.resolve()
        self.checkpoint_dir = workspace_join(self.server_dir, ".run_all/checkpoints")
        self._options: dict[str, str] | None = None
        self._tool_cache: dict[str, dict[str, object]] = {}

    def prepare(
        self, unit_id: str, command_relpath: str
    ) -> PreparedOuterCheckpoint | None:
        seals = []
        if unit_id.startswith("ref:"):
            kind = "reference_alignment"
            inputs = self._reference_inputs(unit_id.removeprefix("ref:"), command_relpath)
        elif unit_id == "assign":
            kind = "assignment"
            inputs = self._assignment_inputs(command_relpath)
        elif unit_id.startswith("q0_chr:") and unit_id.count(":") == 1:
            kind = "q0_chromosome_alignments"
            inputs = self._chromosome_inputs(unit_id.split(":", 1)[1], command_relpath, alignment_only=True, seals=seals)
        elif unit_id.startswith("chr:") and unit_id.count(":") == 1:
            chromosome = unit_id.removeprefix("chr:")
            run_dir = workspace_join(self.server_dir, f"runs/chr_{chromosome}")
            command = workspace_join(self.server_dir, command_relpath)
            # Only a split workspace with manifest-defined operations can declare
            # the annotation unit empty. Legacy wrappers keep the full proof.
            plan = None
            if (command.parent == run_dir and (run_dir / "q0_command.sh").is_file()
                    and (run_dir / "q0_alignment_inputs.json").is_file()):
                plan = load_task_plan(self.server_dir, unit_id, command_relpath)
            if plan is not None and plan.checkpoint_without_tasks:
                kind = "chromosome_annotation_no_work"
                inputs = {"inputs": self._identities([
                    command, run_dir / "generated_command.sh", run_dir / "alignment_tasks.json",
                ])}
            else:
                kind = "chromosome_local"
                inputs = self._chromosome_inputs(chromosome, command_relpath)
        elif unit_id == "finalize_evidence":
            inputs = self._finalize_evidence_inputs(command_relpath)
            if inputs is None:
                return None
            kind = "finalize_evidence"
        else:
            return None
        input_payload = {
            "workflow": WORKFLOW,
            "checkpoint_schema_version": CHECKPOINT_SCHEMA_VERSION,
            "execution_engine_version": EXECUTION_ENGINE_VERSION,
            "unit_id": unit_id,
            "kind": kind,
            "alignment_geometry_version": 2,
            **inputs,
        }
        if kind == "q0_chromosome_alignments":
            input_payload["command_relpath"] = workspace_join(self.server_dir, command_relpath).relative_to(self.server_dir).as_posix()
        checkpoint_path = self.checkpoint_path(unit_id)
        return PreparedOuterCheckpoint(
            unit_id=unit_id,
            kind=kind,
            path=checkpoint_path,
            input_payload=input_payload,
            input_fingerprint=fingerprint(input_payload),
            declared_inputs=tuple(seals),
        )

    def check_direct_inputs(self, unit_id, command_relpath):
        inputs = {"grt_step1": ["grt/q/q0.fa"], "grt_step12": ["grt/q/q0.fa"],
                  "grt_step2": ["grt/q/q1.fa"], "grt_step3": ["grt/q/q2.fa"],
                  "finalize_evidence": ["metadata/grt_final_path.json", "metadata/grt_stage_status.tsv"],
                  "refinement": ["metadata/grt_final_path.json"], "telomere_refinement": ["metadata/grt_final_path.json"],
                  "backbone_q0": ["metadata/backbone_entry.json", "metadata/datasets.tsv"],
                  "lgz_prepare": ["metadata/datasets.tsv"], "grt_prepare": ["metadata/datasets.tsv"],
                  "package_full": ["metadata/package.tsv", "metadata/grt_final_path.json"],
                  "package_light": ["metadata/package.tsv", "metadata/grt_final_path.json"]}
        direct = list(inputs.get(unit_id, ()))
        if unit_id in {"package_full", "package_light", "refinement", "telomere_refinement"}:
            recipe = self._read_single_tsv("metadata/grt_recipe.tsv")
            direct.append(recipe["final_q_relpath"])
        if unit_id.startswith("ref:"):
            reference = self._read_single_tsv("metadata/reference.tsv")
            dataset = next((r for r in self._read_datasets() if r["dataset_name"] == unit_id[4:]), None)
            if dataset is None:
                raise OrchestrationContractError(f"unknown reference alignment: {unit_id}")
            direct.extend(r["fasta_relpath"] for r in (reference, dataset))
        elif unit_id == "assign":
            # A completed no-hit PAF is an allowed direct input, not a failure.
            for r in self._read_datasets():
                paf = workspace_join(self.server_dir, f"runs/{r['dataset_name']}_vs_ref/result.paf")
                if not paf.is_file():
                    raise OrchestrationContractError(f"missing assignment PAF: {paf}")
        for rel in (command_relpath, *direct):
            p = workspace_join(self.server_dir, rel)
            if not p.is_file() or not p.stat().st_size:
                raise OrchestrationContractError(f"{unit_id}: direct input missing or empty: {p}")
            if p.suffix == ".fa":
                with p.open("rb") as stream:
                    if stream.read(1) != b">":
                        raise OrchestrationContractError(f"{unit_id}: invalid FASTA input: {p}")

    def _lgz_command_stamp(self, command_relpath):
        path = self._server_artifact(command_relpath)
        stat = path.stat()
        return [command_relpath, stat.st_size, stat.st_mtime_ns, sha256_file(path, reuse=False)]

    def _expected_donor_scope(self) -> tuple[bool, str]:
        override = os.environ.get("GPM_LGZ_DONOR_POOL_SCOPE", "")
        if override not in ("", "global", SCOPE_POLICY):
            raise ValueError("GPM_LGZ_DONOR_POOL_SCOPE must be 'global' or 'safe_donor_pool_v2'")
        binding, pins = {}, {}
        freeze = workspace_join(self.server_dir, "grt/checkpoints/donor_freeze.json")
        if freeze.is_file():
            payload = json.loads(freeze.read_bytes()).get("fingerprint_payload") or {}
            binding = payload.get("assignment_policy") or {}
            pins = payload.get("locality_policy") or {}
        if not pins and not binding:
            opts_path = workspace_join(self.server_dir, "metadata/prepare_options.tsv")
            if opts_path.is_file():
                try:
                    with opts_path.open(newline="", encoding="utf-8") as handle:
                        options = {row.get("key", ""): row.get("value", "") for row in csv.DictReader(handle, delimiter="\t")}
                except (OSError, UnicodeError, csv.Error):
                    options = {}
                if "donor_scope_policy" in options:
                    pins["donor_scope_policy"] = options["donor_scope_policy"]
                if "donor_policy" in options:
                    binding["policy"] = options["donor_policy"]
        if pins.get("donor_scope_policy") == SCOPE_POLICY:
            return True, ("global" if override == "global" else SCOPE_POLICY)
        if binding.get("policy") == LOCUS_POLICY:
            return True, "global"
        return False, "not_applicable"

    def record_lgz_outputs(self, unit_id, command_relpath=None):
        paths, decision = [], {}
        if command_relpath is not None:
            decision["command_stamp"] = self._lgz_command_stamp(command_relpath)
        for stage in LGZ_STAGE_MAP[unit_id]:
            path = workspace_join(self.server_dir, f"grt/checkpoints/{stage}.json")
            paths.append(path)
            cp = json.loads(path.read_bytes())
            if stage == "step1":
                payload = cp.get("fingerprint_payload", {})
                decision["applied_candidate_backlink_version"] = payload.get("applied_candidate_backlink_version")
                decision["stage0_dovetail"] = (payload.get("stage0_dovetail", "legacy")
                                               if payload.get("assignment_policy") else "not_applicable")
            if stage in ('step1', 'step2'):
                payload = cp.get("fingerprint_payload", {})
                decision[stage + '_decision_policy'] = (REPAIR_POLICY['decision_policy']
                                                        if current_decision_policy(stage, payload) else None)
                decision[stage + '_competition'] = (payload.get('dovetail_competition') if payload.get("assignment_policy") else "not_applicable")
            if stage in ("step1", "step2", "step3"):
                rl_info = cp.get("fingerprint_payload", {}).get("reference_locality")
                decision[stage + "_donor_scope"] = rl_info.get("donor_scope") if isinstance(rl_info, dict) else "not_applicable"
            paths.extend(self._server_artifact(rel) for rel in cp["output_hashes"])
        # Downstream-only units inherit the actual producer policy, not the
        # currently installed code's identity. Never upgrade an old receipt.
        for prior in self._repair_dependencies(unit_id):
            if prior in LGZ_STAGE_MAP[unit_id]:
                continue
            path = workspace_join(self.server_dir, f"grt/checkpoints/{prior}.json")
            payload = json.loads(path.read_bytes()).get("fingerprint_payload", {}) if path.is_file() else {}
            decision[prior + '_decision_policy'] = (REPAIR_POLICY['decision_policy']
                                                     if current_decision_policy(prior, payload) else None)
        atomic_write_json(self.checkpoint_path(unit_id), dict(workflow=WORKFLOW, kind="lgz", status="success",
                          unit_id=unit_id, outputs=self._identities(paths), **decision))

    @staticmethod
    def _repair_dependencies(unit_id):
        stages = LGZ_STAGE_MAP.get(unit_id, ())
        if "step3" in stages or "step2" in stages:
            return ("step1", "step2")
        return ("step1",) if "step1" in stages else ()

    def checkpoint_path(self, unit_id):
        slug = "".join(c if c.isalnum() else "-" for c in unit_id)
        return self.checkpoint_dir / f"{slug[:48]}.{fingerprint(unit_id)[:16]}.json"

    def fast_validate(self, unit_id, command_relpath=None):
        """Hash only the small LGZ command; stat the recorded outputs without reading them."""
        try:
            cp = json.loads(self.checkpoint_path(unit_id).read_bytes())
            if (cp.get("workflow") != WORKFLOW or cp.get("unit_id") != unit_id or cp.get("status") != "success"
                    or not isinstance(cp.get("outputs"), list)
                    or not cp["outputs"] and cp.get("kind") != "chromosome_annotation_no_work"):
                return False, "no successful checkpoint"
            if "step1" in LGZ_STAGE_MAP.get(unit_id, ()):
                if cp.get("applied_candidate_backlink_version") != STEP1_BACKLINK_VERSION:
                    return False, "Step1 applied-candidate ledger differs or is not recorded"
                if cp.get("stage0_dovetail") not in ("not_applicable", stage0_mode()):
                    return False, "Step1 dovetail precedence differs or is not recorded"
            for stage in self._repair_dependencies(unit_id):
                if cp.get(stage + '_decision_policy') != REPAIR_POLICY['decision_policy']:
                    return False, f"{stage} repair decision policy differs or is not recorded"
            for stage in LGZ_STAGE_MAP.get(unit_id, ()):
                if (stage == 'step2' or stage == 'step1' and cp.get('stage0_dovetail') not in ('disabled', 'not_applicable')):
                    if stage + '_competition' not in cp or cp[stage + '_competition'] not in (DOVETAIL_COMPETITION, 'not_applicable'):
                        return False, "dovetail competition policy differs or is not recorded"
                if stage in ("step1", "step2", "step3"):
                    locality_active, expected_scope = self._expected_donor_scope()
                    recorded_scope = cp.get(stage + "_donor_scope")
                    if locality_active:
                        if recorded_scope != expected_scope:
                            return False, f"{stage} donor scope differs or is not recorded"
                    elif recorded_scope not in (None, "not_applicable"):
                        return False, f"{stage} donor scope differs from workspace policy"
            if unit_id in LGZ_STAGE_MAP and command_relpath is not None:
                if cp.get("command_stamp") != self._lgz_command_stamp(command_relpath):
                    return False, "LGZ command changed or not recorded"
            for record in cp["outputs"]:
                path = self._server_artifact(record["path"])
                size = record["size"]
                if (type(size) is not int or not path.is_file() or path.stat().st_size != size
                        or size == 0 and path.suffix not in {".paf", ".log", ".coords"}
                        and not (cp.get("kind") == "lgz" and path.name in {"query.fa", "events.jsonl"})):
                    return False, f"missing or resized output: {path}"
            return True, "checkpoint output sizes match"
        except (AttributeError, OSError, TypeError, KeyError, ValueError, OrchestrationContractError) as exc:
            return False, str(exc)

    def validate(self, prepared: PreparedOuterCheckpoint) -> tuple[bool, str]:
        if not prepared.path.is_file():
            return False, "checkpoint missing"
        try:
            checkpoint = json.loads(prepared.path.read_text(encoding="utf-8"))
            if not isinstance(checkpoint, dict):
                return False, "checkpoint is not an object"
            if (
                checkpoint.get("workflow") != WORKFLOW
                or checkpoint.get("checkpoint_schema_version") != CHECKPOINT_SCHEMA_VERSION
                or checkpoint.get("execution_engine_version") != EXECUTION_ENGINE_VERSION
                or checkpoint.get("unit_id") != prepared.unit_id
                or checkpoint.get("kind") != prepared.kind
                or checkpoint.get("status") != "success"
                or checkpoint.get("input_fingerprint") != prepared.input_fingerprint
            ):
                return False, "checkpoint identity or input fingerprint changed"
            expected_outputs = checkpoint.get("outputs")
            if not isinstance(expected_outputs, list):
                return False, "checkpoint output manifest is invalid"
            current_outputs = self._output_identities(prepared)
            if current_outputs != expected_outputs:
                return False, "checkpoint output manifest or hash changed"
            return True, "checkpoint and outputs are valid"
        except (OSError, UnicodeError, json.JSONDecodeError, OrchestrationContractError) as exc:
            return False, f"checkpoint validation failed: {exc}"

    def migrate_reference_runtime(self, prepared: PreparedOuterCheckpoint, command_relpath: str,
                                  runtime: dict, *, dry_run: bool = False) -> tuple[bool, str]:
        """Rebind only an explicitly reviewed code-only completed-reference update.

        Scientific inputs, parameters, tools, native assets and all outputs must
        still match. Keep the original checkpoint before replacing metadata.
        The dedicated allowlist is narrower than partial native-cache migration.
        """
        if (type(dry_run) is not bool or prepared.kind != "reference_alignment"
                or not prepared.path.is_file() or prepared.path.is_symlink() or prepared.path.parent.is_symlink()):
            return False, "not a completed reference checkpoint"
        prefix = ".prepare_lib/tools/long_cigar_recovery/"
        try:
            original_bytes = prepared.path.read_bytes()
            checkpoint = json.loads(original_bytes)
            if (not isinstance(checkpoint, dict) or checkpoint.get("workflow") != WORKFLOW
                    or checkpoint.get("checkpoint_schema_version") != CHECKPOINT_SCHEMA_VERSION
                    or checkpoint.get("execution_engine_version") != EXECUTION_ENGINE_VERSION
                    or checkpoint.get("unit_id") != prepared.unit_id or checkpoint.get("kind") != prepared.kind
                    or checkpoint.get("status") != "success"):
                return False, "completed checkpoint contract differs"
            previous = checkpoint.get("input_payload")
            current = prepared.input_payload
            if not isinstance(previous, dict) or checkpoint.get("input_fingerprint") != fingerprint(previous):
                return False, "completed checkpoint input binding differs"
            if {k:v for k,v in previous.items() if k != "inputs"} != {k:v for k,v in current.items() if k != "inputs"}:
                return False, "reference parameters or tools changed"
            old = {row["path"]: row for row in previous["inputs"]}
            new = {row["path"]: row for row in current["inputs"]}
            if (len(old) != len(previous["inputs"]) or len(new) != len(current["inputs"])
                    or set(old) != set(new)):
                return False, "reference input inventory changed"
            code = runtime.get("files_sha256", {})
            if not code or any(prefix + name not in old for name in code):
                return False, "completed runtime code inventory missing"
            old_profile = fingerprint({name: old[prefix + name]["sha256"] for name in code})
            new_profile = fingerprint(code)
            if [old_profile, new_profile] not in runtime.get("completed_reference_resume_source_profiles", []):
                return False, "completed reference runtime transition is not reviewed"
            if any(new[prefix + name]["sha256"] != digest for name, digest in code.items()):
                return False, "current runtime code differs from its validated manifest"
            if (new.get(prefix + "branch-runtime.json", {}).get("sha256") != runtime.get("sha256")
                    or new.get(prefix + "resume-base.json", {}).get("sha256") != runtime.get("handoff_base_sha256")):
                return False, "current runtime metadata binding differs"
            mutable = {prefix + name for name in code} | {prefix + "branch-runtime.json", prefix + "resume-base.json"}
            changed = [name for name in old if old[name] != new[name]]
            if not changed or any(name not in mutable for name in changed):
                return False, "non-runtime reference input or native asset changed"
            outputs = checkpoint.get("outputs")
            if not isinstance(outputs, list) or self._output_identities(prepared) != outputs:
                return False, "completed reference outputs changed"
            refreshed = self.prepare(prepared.unit_id, command_relpath)
            if (refreshed is None or refreshed.input_fingerprint != prepared.input_fingerprint
                    or prepared.path.read_bytes() != original_bytes):
                return False, "reference inputs or checkpoint changed during migration validation"
            if not isinstance(checkpoint.get("runtime_transitions", []), list):
                return False, "completed checkpoint transition history is invalid"
            reason = f"reviewed runtime-only reference transition {old_profile} -> {new_profile}"
            if dry_run:
                return True, reason + " (read only)"
            backup = prepared.path.with_name(prepared.path.name + ".before-runtime-" + uuid.uuid4().hex)
            with backup.open("xb") as handle:
                handle.write(original_bytes)
            updated = dict(checkpoint)
            updated.update(input_payload=current, input_fingerprint=prepared.input_fingerprint)
            updated["runtime_transitions"] = [*checkpoint.get("runtime_transitions", []),
                {"from_source_profile":old_profile, "to_source_profile":new_profile,
                 "previous_input_fingerprint":checkpoint["input_fingerprint"],
                 "previous_checkpoint":str(backup.relative_to(self.server_dir)),
                 "outputs_unchanged":True}]
            try:
                atomic_write_json(prepared.path, updated)
                valid, detail = self.validate(prepared)
                if not valid:
                    raise OrchestrationContractError(detail)
            except BaseException:
                atomic_write_json(prepared.path, checkpoint)
                raise
            return True, reason
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, OrchestrationContractError) as exc:
            return False, f"completed reference runtime migration refused: {exc}"

    def commit(self, prepared: PreparedOuterCheckpoint, *, expect_no_outputs: bool = False) -> Path:
        outputs = self._output_identities(prepared)
        if expect_no_outputs and outputs:
            raise OrchestrationContractError("empty chromosome plan unexpectedly declares outputs")
        if strict_verify() and prepared.kind == "q0_chromosome_alignments":
            # Bind outputs to the inputs captured BEFORE execution, including
            # manual runs. A new manager also refreshes tool/option identities.
            current = OuterCheckpointManager(self.server_dir).prepare(
                prepared.unit_id, str(prepared.input_payload["command_relpath"]))
            if current is None or current.input_fingerprint != prepared.input_fingerprint:
                raise OrchestrationContractError("q0 alignment inputs changed during execution")
        if prepared.kind == "q0_chromosome_alignments":
            if not prepared.declared_inputs or any(DeclaredInput.capture(seal.path) != seal
                                                   for seal in prepared.declared_inputs):
                raise OrchestrationContractError("q0 alignment inputs changed during execution")
        checkpoint = {
            "workflow": WORKFLOW,
            "checkpoint_schema_version": CHECKPOINT_SCHEMA_VERSION,
            "execution_engine_version": EXECUTION_ENGINE_VERSION,
            "unit_id": prepared.unit_id,
            "kind": prepared.kind,
            "status": "success",
            "input_fingerprint": prepared.input_fingerprint,
            "input_payload": prepared.input_payload,
            "verification": "sha256" if strict_verify() else "size_mtime",
            "outputs": outputs,
        }
        atomic_write_json(prepared.path, checkpoint)
        return prepared.path

    def validate_grt_unit(self, unit_id: str) -> tuple[bool, str]:
        """Compatibility method for existing runner integrations."""
        return self.validate_lgz_unit(unit_id)

    def validate_lgz_unit(self, unit_id: str) -> tuple[bool, str]:
        stages = LGZ_STAGE_MAP.get(unit_id)
        if stages is None:
            return True, "no LGZ checkpoint validation required"
        status_rows = self._read_tsv("metadata/grt_stage_status.tsv")
        for stage in stages:
            checkpoint_path = workspace_join(self.server_dir, f"grt/checkpoints/{stage}.json")
            if not checkpoint_path.is_file():
                return False, f"LGZ checkpoint is missing: {checkpoint_path}"
            try:
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                return False, f"LGZ checkpoint cannot be read: {checkpoint_path}: {exc}"
            if not isinstance(checkpoint, dict):
                return False, f"LGZ checkpoint is not an object: {checkpoint_path}"
            if (
                checkpoint.get("workflow") != LGZ_WORKFLOW
                or checkpoint.get("stage") != stage
                or checkpoint.get("status") != "success"
                or not isinstance(checkpoint.get("input_fingerprint"), str)
                or not checkpoint.get("input_fingerprint")
            ):
                return False, f"LGZ checkpoint identity/status is invalid: {checkpoint_path}"
            output_hashes = checkpoint.get("output_hashes")
            if not isinstance(output_hashes, dict) or not output_hashes:
                return False, f"LGZ checkpoint output manifest is invalid: {checkpoint_path}"
            for relpath, expected_hash in output_hashes.items():
                if not isinstance(relpath, str) or not isinstance(expected_hash, str):
                    return False, f"LGZ checkpoint output entry is invalid: {checkpoint_path}"
                try:
                    output_path = self._server_artifact(relpath)
                except OrchestrationContractError as exc:
                    return False, str(exc)
                if not output_path.is_file():
                    return False, f"LGZ checkpoint output is missing: {output_path}"
                if not strict_verify() and relpath.startswith("grt/q/") and output_path.suffix == ".fa":
                    try:
                        output_header(output_path)
                    except ValueError as exc:
                        return False, str(exc)
                if strict_verify() and sha256_file(output_path) != expected_hash:
                    return False, f"LGZ checkpoint output hash changed: {output_path}"
            required_directories = checkpoint.get("required_directories", [])
            if not isinstance(required_directories, list):
                return False, f"LGZ checkpoint directory manifest is invalid: {checkpoint_path}"
            for relpath in required_directories:
                try:
                    directory = self._server_artifact(relpath) if isinstance(relpath, str) else None
                except OrchestrationContractError as exc:
                    return False, str(exc)
                if directory is None or not directory.is_dir():
                    return False, f"LGZ checkpoint directory is missing: {directory}"
            matching_rows = [row for row in status_rows if row.get("stage") == stage]
            if len(matching_rows) != 1 or matching_rows[0].get("status") != "success":
                return False, f"LGZ stage status is incomplete: {stage}"
            row = matching_rows[0]
            if row.get("checkpoint_relpath") != f"grt/checkpoints/{stage}.json":
                return False, f"LGZ stage checkpoint path is invalid: {stage}"
            repair_receipt = stage in ("step1", "step2")
            if strict_verify() or repair_receipt:
                if row.get("checkpoint_sha256") != sha256_file(checkpoint_path, reuse=not repair_receipt):
                    return False, f"LGZ stage checkpoint hash changed: {stage}"
            try:
                if repair_receipt and not current_decision_policy(stage, checkpoint.get("fingerprint_payload", {})):
                    return False, f"{stage} repair decision policy differs or is not recorded"
                if stage == "step1":
                    validate_step1_ledger(self.server_dir, checkpoint)
                if stage == "step2":
                    validate_step2_receipt(self.server_dir, checkpoint)
                if stage in ("step1", "step2", "step3"):
                    locality_active, expected_scope = self._expected_donor_scope()
                    rl_info = checkpoint.get("fingerprint_payload", {}).get("reference_locality")
                    if locality_active or rl_info is not None:
                        if (
                            not isinstance(rl_info, dict)
                            or rl_info.get("kernel") != LOCALITY_KERNEL
                            or rl_info.get("donor_scope") != expected_scope
                        ):
                            return False, f"LGZ {stage} reference locality identity or donor scope differs"
                        logical = locality_snapshot(stage)
                        loc_path = self._server_artifact(logical)
                        expected_loc = output_hashes.get(loc_path.relative_to(self.server_dir).as_posix(), output_hashes.get(logical))
                        if not loc_path.is_file() or expected_loc is None or sha256_file(loc_path, reuse=False) != expected_loc:
                            return False, f"missing or altered {stage} reference locality snapshot"
                        if stage in ("step2", "step3"):
                            step1_loc = self._server_artifact(locality_snapshot("step1"))
                            if not step1_loc.is_file() or step1_loc.read_bytes() != loc_path.read_bytes():
                                return False, f"{stage} reference locality snapshot differs from step1"
                if "source_authorization" in checkpoint.get("fingerprint_payload", {}):
                    # Standalone downstream units inherit all earlier repair decisions.
                    upstream = {"step2": ("step1",), "step3": ("step1", "step2")}
                    for prior in upstream.get(stage, ()):
                        if prior in stages:
                            continue
                        rel = f"grt/checkpoints/{prior}.json"
                        previous = [r for r in status_rows if r["stage"] == prior]
                        path = self._server_artifact(rel)
                        if (len(previous) != 1 or previous[0].get("status") != "success" or
                                previous[0].get("checkpoint_relpath") != rel or
                                previous[0].get("checkpoint_sha256") != sha256_file(path, reuse=False)):
                            return False, f"unbound upstream {prior} checkpoint"
                        cp = json.loads(path.read_bytes())
                        if prior == "step1":
                            validate_step1_ledger(self.server_dir, cp, required=True)
                        else:
                            validate_step2_receipt(self.server_dir, cp)
            except (OSError, ValueError, ContractError) as exc:
                return False, str(exc)
        return True, f"LGZ checkpoints valid: {', '.join(stages)}"

    def publish_validated_evidence(self, channel: Path, run_id: str) -> tuple[bool, str]:
        """The child assembled the files. The lock owner is the sole validator."""
        inputs = {}
        try:
            summary = validate_contract(self.server_dir, capture=inputs, publication=True, runtime=True)
            path = workspace_join(self.server_dir, "metadata/grt_contract_summary.json")
            write_evidence_summary(path, summary)
        except (OSError, ValueError, ContractError) as exc:
            return False, f"evidence contract validation failed: {exc}"
        try:
            # Workspace child scripts execute under .lib/tools whose contract schema
            # copy has a distinct path/inode from the external server runtime copy.
            # When the two schema files are byte-identical, bind the handoff to the
            # workspace copy so same-run refinement/telomere reuse actually triggers.
            handoff_inputs = inputs
            if handoff_inputs:
                ws_schema = workspace_join(self.server_dir, ".prepare_lib/contracts/grt_precomputed_v2.json")
                if (
                    ws_schema.is_file()
                    and not ws_schema.is_symlink()
                    and ws_schema.resolve() != DEFAULT_SCHEMA_PATH.resolve()
                    and sha256_file(ws_schema) == sha256_file(DEFAULT_SCHEMA_PATH)
                ):
                    handoff_inputs = {**handoff_inputs, "schema": validation_signature(ws_schema)}
            write_handoff(channel, self.server_dir, run_id, handoff_inputs, path)
        except OSError as exc:
            # The complete check and its public summary succeeded. No worker
            # needs this optional private optimization to operate correctly.
            return True, f"evidence valid; validation handoff unavailable: {exc}"
        return True, "evidence and Server contract are valid"

    def validate_evidence(self) -> tuple[bool, str]:
        required = [
            workspace_join(self.server_dir, "metadata/grt_contract_summary.json"),
            workspace_join(self.server_dir, "metadata/grt_used_contigs.tsv"),
            workspace_join(self.server_dir, "metadata/grt_final_path.json"),
        ]
        missing = next((path for path in required if not path.is_file()), None)
        if missing is not None:
            return False, f"evidence output is missing: {missing}"
        try:
            summary = validate_contract(self.server_dir, runtime=True)
            recorded = json.loads(
                (workspace_join(self.server_dir, "metadata/grt_contract_summary.json")).read_text(encoding="utf-8")
            )
            if not isinstance(recorded, dict):
                return False, "evidence contract summary is not an object"
            for key in ("workflow", "schema_version", "q0_sha256", "q4_sha256"):
                if recorded.get(key) != summary.get(key):
                    return False, f"evidence contract summary disagrees for {key}"
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, ContractError) as exc:
            return False, f"evidence contract validation failed: {exc}"
        return True, "evidence and Server contract are valid"

    def _server_artifact(self, relpath: str) -> Path:
        path = Path(relpath)
        if not relpath or path.is_absolute() or ".." in path.parts or "\\" in relpath:
            raise OrchestrationContractError(f"invalid LGZ artifact path: {relpath!r}")
        resolved = (workspace_join(self.server_dir, path)).resolve()
        try:
            resolved.relative_to(self.server_dir)
        except ValueError as exc:
            raise OrchestrationContractError(
                f"LGZ artifact escapes the Server workspace: {relpath!r}"
            ) from exc
        return resolved

    def validate_package(self, package_kind: str) -> tuple[bool, str]:
        if package_kind not in {"full", "light"}:
            return False, f"unsupported delivery package kind: {package_kind}"
        return validate_delivery_staging(self.server_dir, package_kind)

    def _read_options(self) -> dict[str, str]:
        if self._options is not None:
            return self._options
        path = workspace_join(self.server_dir, "metadata/prepare_options.tsv")
        try:
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
        except (OSError, UnicodeError, csv.Error) as exc:
            raise OrchestrationContractError(f"cannot read prepare options {path}: {exc}") from exc
        options = {row.get("key", ""): row.get("value", "") for row in rows}
        if not options.get("alignment_engine") or not options.get("threads"):
            raise OrchestrationContractError(f"prepare options are incomplete: {path}")
        self._options = options
        return options

    def _selected_options(self, keys: Iterable[str]) -> dict[str, str]:
        options = self._read_options()
        selected = {key: options.get(key, "") for key in keys}
        if "minimap_preset" in selected and options.get("minimap_filter_scope") == "project":
            selected["minimap_filter"] = options["minimap_filter"]
        return selected

    def _read_single_tsv(self, relpath: str) -> dict[str, str]:
        path = workspace_join(self.server_dir, relpath)
        try:
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
        except (OSError, UnicodeError, csv.Error) as exc:
            raise OrchestrationContractError(f"cannot read {path}: {exc}") from exc
        if len(rows) != 1:
            raise OrchestrationContractError(f"expected one row in {path}")
        return rows[0]

    def _read_datasets(self) -> list[dict[str, str]]:
        path = workspace_join(self.server_dir, "metadata/datasets.tsv")
        try:
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
        except (OSError, UnicodeError, csv.Error) as exc:
            raise OrchestrationContractError(f"cannot read {path}: {exc}") from exc
        if not rows:
            raise OrchestrationContractError(f"datasets table is empty: {path}")
        return rows

    def _identities(self, paths: Iterable[Path], *, validate_paf_geometry: bool = False,
                    fresh: bool = False) -> list[dict[str, object]]:
        if not strict_verify():
            result = []
            for path in sorted({p.resolve() for p in paths}, key=str):
                try:
                    st = path.stat()
                except OSError as exc:
                    raise OrchestrationContractError(f"artifact unavailable: {path}") from exc
                if validate_paf_geometry:
                    try:
                        output_header(path)
                    except ValueError as exc:
                        raise OrchestrationContractError(str(exc)) from exc
                try:
                    label = path.relative_to(self.server_dir).as_posix()
                except ValueError:
                    label = str(path)
                if st.st_size < FAST_STAT_MIN_BYTES:
                    result.append(dict(path=label, size=st.st_size, sha256=sha256_file(path, reuse=not fresh)))
                else:
                    result.append(dict(path=label, size=st.st_size, mtime_ns=st.st_mtime_ns))
            return result
        if not validate_paf_geometry:
            unique = sorted({path.resolve() for path in paths}, key=str)
            return [file_identity(path, relative_to=self.server_dir, fresh=fresh) for path in unique]
        # Determine validation from the declared filename, but keep receipt
        # labels/order on the same resolved paths as the content proof.
        resolutions = [(path, path.resolve()) for path in paths]
        pafs = {resolved: path for path, resolved in resolutions if path.suffix.lower() == ".paf"}
        result = []
        for path in sorted({resolved for _declared, resolved in resolutions}, key=str):
            if path not in pafs:
                result.append(file_identity(path, relative_to=self.server_dir))
                continue
            record = paf_file_identity(pafs[path], relative_to=self.server_dir, require_cigar=True)
            if record["path"] != path.relative_to(self.server_dir).as_posix():
                raise OrchestrationContractError(f"PAF output path changed during validation: {pafs[path]}")
            result.append(record)
        return result

    def _tool_identity(self, command: str) -> dict[str, object]:
        cached = self._tool_cache.get(command)
        if cached is not None:
            return cached
        resolved_value = shutil.which(command)
        if not resolved_value:
            raise OrchestrationContractError(f"required checkpoint tool is missing: {command}")
        resolved = Path(resolved_value).resolve()
        if not resolved.is_file():
            raise OrchestrationContractError(f"checkpoint tool is not a file: {resolved}")
        identity = {
            "command": command,
            "resolved": str(resolved),
            "size": resolved.stat().st_size,
            "sha256": sha256_file(resolved),
        }
        self._tool_cache[command] = identity
        return identity

    @staticmethod
    def _repeat_cen_scan(operation: Path) -> bool:
        command = operation / "command.sh"
        return command.is_file() and "/tools/cen_scan.py" in command.read_text(encoding="utf-8")

    @staticmethod
    def _scan_inputs(operation: Path) -> tuple[bool, bool]:
        command = operation / "command.sh"
        text = command.read_text(encoding="utf-8") if command.is_file() else ""
        options = {token.split("=", 1)[0] for token in shlex.split(text, comments=True)}
        reference = "--reference-fasta" in options
        # Older scripts (including wrappers) always scan datasets.
        return reference, not reference or "--dataset" in options

    def _alignment_tools(self) -> list[dict[str, object]]:
        engine = self._read_options()["alignment_engine"]
        if engine != "minimap2":
            raise OrchestrationContractError(
                f"unsupported alignment engine: {engine}; only minimap2 is supported"
            )
        return [self._tool_identity("minimap2")]

    def _alignment_options(self) -> dict[str, str]:
        return self._selected_options(
            [
                "alignment_engine",
                "threads",
                "minimap_preset",
            ]
        )

    def _reference_inputs(self, dataset_name: str, command_relpath: str) -> dict[str, object]:
        reference = self._read_single_tsv("metadata/reference.tsv")
        dataset = next(
            (row for row in self._read_datasets() if row.get("dataset_name") == dataset_name),
            None,
        )
        if dataset is None:
            raise OrchestrationContractError(f"unknown reference-alignment dataset: {dataset_name}")
        paths = [
            workspace_join(self.server_dir, command_relpath),
            workspace_join(self.server_dir, "metadata/reference.tsv"),
            workspace_join(self.server_dir, "metadata/datasets.tsv"),
            workspace_join(self.server_dir, reference["fasta_relpath"]),
            workspace_join(self.server_dir, reference["fai_relpath"]),
            workspace_join(self.server_dir, dataset["fasta_relpath"]),
            workspace_join(self.server_dir, dataset["fai_relpath"]),
        ]
        branch_runtime = workspace_join(self.server_dir, ".prepare_lib/tools/long_cigar_recovery")
        if (strict_verify() and branch_runtime.is_dir() and "long_cigar_recovery/server_alignment.py"
                in (workspace_join(self.server_dir, command_relpath)).read_text(encoding="utf-8")):
            paths.extend(sorted(p for p in branch_runtime.rglob("*")
                                if p.is_file() and "__pycache__" not in p.parts))
        manifest = (workspace_join(self.server_dir, command_relpath)).parent / "alignment_tasks.json"
        if manifest.is_file():
            paths.append(manifest)
        parameters = self._alignment_options()
        fraction = self._read_options().get("minimap_filter", "default")
        if fraction != "default":
            parameters["minimap_filter"] = fraction
        return {
            "parameters": parameters,
            "tools": self._alignment_tools(),
            "inputs": self._identities(paths),
        }

    def _assignment_inputs(self, command_relpath: str) -> dict[str, object]:
        reference = self._read_single_tsv("metadata/reference.tsv")
        datasets = self._read_datasets()
        paths = [
            workspace_join(self.server_dir, command_relpath),
            workspace_join(self.server_dir, ".prepare_lib/tools/track_member_order.py"),
            workspace_join(self.server_dir, "metadata/package.tsv"),
            workspace_join(self.server_dir, "metadata/prepare_options.tsv"),
            workspace_join(self.server_dir, "metadata/reference.tsv"),
            workspace_join(self.server_dir, "metadata/datasets.tsv"),
            workspace_join(self.server_dir, reference["fasta_relpath"]),
            workspace_join(self.server_dir, reference["fai_relpath"]),
        ]
        for dataset in datasets:
            paths.extend(
                [
                    workspace_join(self.server_dir, dataset["fasta_relpath"]),
                    workspace_join(self.server_dir, dataset["fai_relpath"]),
                    workspace_join(self.server_dir, f"runs/{dataset['dataset_name']}_vs_ref/result.paf"),
                    workspace_join(self.server_dir, f"runs/{dataset['dataset_name']}_vs_ref/tool_version.txt"),
                ]
            )
            for receipt_name in ("command.sh", "result.alignment.json"):
                receipt = workspace_join(self.server_dir, f"runs/{dataset['dataset_name']}_vs_ref/{receipt_name}")
                if receipt.is_file():
                    paths.append(receipt)
        for optional in [
            workspace_join(self.server_dir, ".prepare_lib/tools/assign_chr_groups.py"),
            workspace_join(self.server_dir, ".prepare_lib/tools/lgz_core/reference_locality.py"),
            workspace_join(self.server_dir, ".prepare_lib/tools/alignment_tasks.py"),
            workspace_join(self.server_dir, ".prepare_lib/tools/self_alignment_batches.py"),
            workspace_join(self.server_dir, "tel/rules.tsv"),
            workspace_join(self.server_dir, "cen/reference.tsv"),
            workspace_join(self.server_dir, "cen/library.fa"),
            workspace_join(self.server_dir, "metadata/annotation_library_snapshot.json"),
            workspace_join(self.server_dir, ".prepare_lib/tools/tel_scan.py"),
            workspace_join(self.server_dir, ".prepare_lib/tools/cen_scan.py"),
            workspace_join(self.server_dir, ".prepare_lib/tools/annotation_library.py"),
        ]:
            if optional.is_file():
                paths.append(optional)
        centromere_dir = workspace_join(self.server_dir, "data/centromere")
        if centromere_dir.is_dir():
            paths.extend(path for path in centromere_dir.rglob("*") if path.is_file())
        parameters = self._selected_options(
            [
                "chr_assignment_min_coverage_percent",
                "alignment_engine",
                "threads",
                "minimap_preset",
                "skip_self",
                "tel_enabled",
                "cen_enabled",
                "cen_min_len",
                "cen_min_identity",
            ]
        )
        if "chr_assignment_policy" in self._read_options():
            parameters["chr_assignment_policy"] = self._read_options()["chr_assignment_policy"]
        return {
            "parameters": parameters,
            "tools": [self._tool_identity("python3")],
            "inputs": self._identities(paths),
        }

    @staticmethod
    def _chromosome_operations(run_dir: Path, *, alignment_only: bool = False) -> list[Path]:
        # Old prepared chr commands retain their all-in-one checkpoint shape.
        # New workspaces have separate q0 alignment and later annotation units.
        split = (run_dir / "q0_command.sh").is_file()
        operations = []
        declared = None
        descriptor = run_dir / "q0_alignment_inputs.json"
        if descriptor.is_file():
            if alignment_only:
                rows = json.loads(descriptor.read_text(encoding="utf-8"))["alignments"]
                declared = {Path(row["run_dir"]).name for row in rows}
            else:
                rows = json.loads((run_dir / "alignment_tasks.json").read_text(encoding="utf-8"))["tasks"]
                declared = {Path(row["command"]).parent.name for row in rows}
        for child in sorted(run_dir.iterdir()):
            if declared is not None and child.name not in declared:
                continue
            if not child.is_dir() or child.name in {"datasets", "add_ctg"}:
                continue
            scan = child.name in {"tel_scan", "cen_scan"}
            if alignment_only and scan:
                continue
            if not alignment_only and split and not scan:
                continue
            operations.append(child)
        return operations

    def _chromosome_inputs(self, chromosome: str, command_relpath: str,
                           *, alignment_only: bool = False, seals=None) -> dict[str, object]:
        run_dir = workspace_join(self.server_dir, f"runs/chr_{chromosome}")
        split = (run_dir / "q0_command.sh").is_file()
        paths = [
            workspace_join(self.server_dir, command_relpath),
            run_dir / ("q0_generated_command.sh" if alignment_only else "generated_command.sh"),
            workspace_join(self.server_dir, "metadata/prepare_options.tsv"),
            workspace_join(self.server_dir, "metadata/chr_assignments.tsv"),
            workspace_join(self.server_dir, "metadata/track_member_orders.tsv"),
        ]
        manifest = run_dir / ("q0_alignment_tasks.json" if alignment_only else "alignment_tasks.json")
        if alignment_only or split or manifest.is_file():
            paths.append(manifest)
        descriptor = run_dir / "q0_alignment_inputs.json"
        if alignment_only and descriptor.is_file():
            paths.append(descriptor)
        datasets_dir = run_dir / "datasets"
        if datasets_dir.is_dir():
            paths.extend(path for path in datasets_dir.rglob("*") if path.is_file())
        operations = self._chromosome_operations(run_dir, alignment_only=alignment_only)
        if any(child.name in {"tel_scan", "cen_scan"} and self._scan_inputs(child)[0] for child in operations):
            paths.append(workspace_join(self.server_dir, f"data/reference/chrs/{chromosome}.fa"))
        for child in operations:
            command = child / "command.sh"
            if command.is_file():
                paths.append(command)
            paths.extend(path for path in child.glob("*.fa") if path.is_file())
            batch_manifest = child / "self_batch_manifest.json"
            if batch_manifest.is_file():
                paths.append(batch_manifest)
                paths.extend(
                    path
                    for pattern in ("batches/batch-*/command.sh", "batches/batch-*/query.fa")
                    for path in child.glob(pattern)
                    if path.is_file()
                )
            for support_name in ("self_name_map.tsv", "restore_self_paf.py"):
                support_path = child / support_name
                if support_path.is_file():
                    paths.append(support_path)
        optional_names = [".prepare_lib/tools/self_alignment_batches.py"] if alignment_only else [
            ".prepare_lib/tools/self_alignment_batches.py",
            "tel/rules.tsv", "cen/reference.tsv", "cen/library.fa",
            "metadata/annotation_library_snapshot.json",
            ".prepare_lib/tools/tel_scan.py", ".prepare_lib/tools/cen_scan.py", ".prepare_lib/tools/annotation_library.py",
        ]
        for name in optional_names:
            path = workspace_join(self.server_dir, name)
            if path.is_file():
                paths.append(path)
        if not alignment_only:
            centromere_dir = workspace_join(self.server_dir, "data/centromere")
            if centromere_dir.is_dir():
                paths.extend(path for path in centromere_dir.rglob("*") if path.is_file())
        has_alignment = any(child.name not in {"tel_scan", "cen_scan"} for child in operations)
        cen_scan = next((child for child in operations if child.name == "cen_scan"), None)
        repeat_scan = cen_scan is not None and self._repeat_cen_scan(cen_scan)
        tools = self._alignment_tools() if has_alignment or (cen_scan and not repeat_scan) else []
        if repeat_scan:
            tools.extend([self._tool_identity("nucmer"), self._tool_identity("show-coords")])
        uses_python = any(child.name in {"tel_scan", "cen_scan"}
                          or (child / "restore_self_paf.py").is_file() for child in operations)
        if uses_python:
            tools.append(self._tool_identity("python3"))
        if seals is not None:
            # Capture each declared name BEFORE _identities resolves/deduplicates
            # targets. Two aliases of one FASTA must each remain unchanged.
            seals.extend(DeclaredInput.capture(path) for path in sorted(set(paths)))
        return {
            "parameters": self._selected_options([
                "alignment_engine", "threads", "minimap_preset", "skip_self",
                "tel_enabled", "cen_enabled", "cen_min_len", "cen_min_identity",
            ]),
            "tools": tools,
            # Strict Q0 prepare and commit must each observe the actual bytes,
            # even if a dirty shared mmap has not advanced the stat signature.
            "inputs": self._identities(paths, fresh=alignment_only),
        }

    def _output_identities(
        self, prepared: PreparedOuterCheckpoint
    ) -> list[dict[str, object]]:
        if prepared.kind == "reference_alignment":
            dataset_name = prepared.unit_id.removeprefix("ref:")
            paths = [
                workspace_join(self.server_dir, f"runs/{dataset_name}_vs_ref/result.paf"),
                workspace_join(self.server_dir, f"runs/{dataset_name}_vs_ref/tool_version.txt"),
            ]
        elif prepared.kind == "assignment":
            paths = self._assignment_output_paths()
        elif prepared.kind == "q0_chromosome_alignments":
            chromosome = prepared.unit_id.split(":", 1)[1]
            paths = self._chromosome_output_paths(chromosome, alignment_only=True)
        elif prepared.kind == "chromosome_local":
            chromosome = prepared.unit_id.removeprefix("chr:")
            paths = self._chromosome_output_paths(chromosome)
        elif prepared.kind == "chromosome_annotation_no_work":
            return []
        elif prepared.kind == "finalize_evidence":
            paths = self._finalize_evidence_output_paths()
        else:
            raise OrchestrationContractError(f"unsupported checkpoint kind: {prepared.kind}")
        return self._identities(paths, validate_paf_geometry=True)

    def _finalize_evidence_inputs(self, command_relpath: str) -> dict[str, object] | None:
        required_relpaths = [
            command_relpath,
            "metadata/package.tsv",
            "metadata/datasets.tsv",
            "metadata/reference.tsv",
            "metadata/chr_assignments.tsv",
            "metadata/source_seq_locator.tsv",
            "metadata/grt_events.jsonl",
            "metadata/grt_final_path.json",
            "metadata/grt_q_segments.tsv",
            "metadata/grt_stage_status.tsv",
        ]
        paths: list[Path] = []
        for relpath in required_relpaths:
            path = workspace_join(self.server_dir, relpath)
            if not path.is_file():
                return None
            paths.append(path)
        for optional_relpath in [
            ".prepare_lib/tools/lgz_evidence_package.py",
            "metadata/prepare_options.tsv",
            "grt/checkpoints/step3.json",
            "grt/checkpoints/finalize.json",
            "metadata/grt_q0_freeze.json",
            "metadata/backbone_entry.json",
        ]:
            optional = workspace_join(self.server_dir, optional_relpath)
            if optional.is_file():
                paths.append(optional)
        return {
            "schema_sha256": sha256_file(DEFAULT_SCHEMA_PATH),
            "inputs": self._identities(paths),
        }

    def _finalize_evidence_output_paths(self) -> list[Path]:
        paths = [
            workspace_join(self.server_dir, relpath)
            for relpath in (
                "metadata/grt_contract_summary.json",
                "metadata/grt_used_contigs.tsv",
                "metadata/grt_evidence_registry.tsv",
                "metadata/grt_tool_versions.tsv",
            )
        ]
        display_dir = workspace_join(self.server_dir, "grt/evidence/display")
        if display_dir.is_dir():
            if strict_verify():
                paths.extend(path for path in display_dir.rglob("*") if path.is_file())
            else:
                for checkpoint in display_dir.rglob("checkpoint.json"):
                    paths.extend(checkpoint.with_name(name) for name in ("checkpoint.json", "query.fa", "target.fa", "result.paf"))
        return paths

    def _assignment_output_paths(self) -> list[Path]:
        paths = [
            workspace_join(self.server_dir, "metadata/chr_assignments.tsv"),
            workspace_join(self.server_dir, "metadata/track_member_orders.tsv"),
            workspace_join(self.server_dir, "metadata/source_seq_locator.tsv"),
            workspace_join(self.server_dir, "metadata/source_seq_n_regions.tsv"),
            workspace_join(self.server_dir, "metadata/reference_chr_locator.tsv"),
        ]
        for root_relpath in ["data/reference/chrs", "data/partitions"]:
            root = workspace_join(self.server_dir, root_relpath)
            if not root.is_dir():
                raise OrchestrationContractError(f"assignment output directory is missing: {root}")
            paths.extend(path for path in root.rglob("*") if path.is_file())
        locator_rows = self._read_tsv("metadata/reference_chr_locator.tsv")
        chromosome_names = [row.get("reference_chr_name", "") for row in locator_rows]
        if not chromosome_names or any(not name for name in chromosome_names):
            raise OrchestrationContractError(
                "reference chromosome locator contains no valid chromosome names"
            )
        chr_dirs = [workspace_join(self.server_dir, f"runs/chr_{name}") for name in chromosome_names]
        for run_dir in chr_dirs:
            for required in [run_dir / "command.sh", run_dir / "generated_command.sh"]:
                paths.append(required)
            manifest = run_dir / "alignment_tasks.json"
            if manifest.is_file():
                paths.append(manifest)
            if (run_dir / "q0_command.sh").is_file():
                paths.extend(run_dir / name for name in (
                    "q0_command.sh", "q0_generated_command.sh", "q0_alignment_tasks.json"))
            datasets_dir = run_dir / "datasets"
            if datasets_dir.is_dir():
                paths.extend(path for path in datasets_dir.rglob("*") if path.is_file())
            descriptor = run_dir / "q0_alignment_inputs.json"
            if descriptor.is_file():
                paths.append(descriptor)
                operation_dirs = sorted(set(self._chromosome_operations(run_dir, alignment_only=True)
                                            + self._chromosome_operations(run_dir)))
            else:
                operation_dirs = [child for child in run_dir.iterdir()
                                  if child.is_dir() and child.name not in {"datasets", "add_ctg"}]
            for child in operation_dirs:
                command = child / "command.sh"
                if command.is_file():
                    paths.append(command)
                paths.extend(path for path in child.glob("*.fa") if path.is_file())

                for support_name in ("self_name_map.tsv", "restore_self_paf.py"):

                    support_path = child / support_name

                    if support_path.is_file():

                        paths.append(support_path)
        return paths

    def _read_tsv(self, relpath: str) -> list[dict[str, str]]:
        path = workspace_join(self.server_dir, relpath)
        try:
            with path.open(newline="", encoding="utf-8") as handle:
                return list(csv.DictReader(handle, delimiter="\t"))
        except (OSError, UnicodeError, csv.Error) as exc:
            raise OrchestrationContractError(f"cannot read {path}: {exc}") from exc

    def _chromosome_output_paths(self, chromosome: str, *, alignment_only: bool = False) -> list[Path]:
        run_dir = workspace_join(self.server_dir, f"runs/chr_{chromosome}")
        paths: list[Path] = []
        operation_dirs = self._chromosome_operations(run_dir, alignment_only=alignment_only)
        if not alignment_only:
            for kind in ("tel", "cen"):
                ref_marks = workspace_join(self.server_dir, f"{kind}/reference_marks/chr_{chromosome}.tsv")
                scan = run_dir / f"{kind}_scan"
                if ref_marks.is_file() or (scan in operation_dirs and self._scan_inputs(scan)[0]):
                    paths.append(ref_marks)
        for operation in operation_dirs:
            if operation.name == "tel_scan":
                if not self._scan_inputs(operation)[1]:
                    continue
                tel_outputs = sorted((workspace_join(self.server_dir, f"tel/chr_{chromosome}")).glob("*.tsv"))
                if not tel_outputs:
                    raise OrchestrationContractError(
                        f"telomere scan outputs are missing for chromosome {chromosome}"
                    )
                paths.extend(tel_outputs)
                continue
            if operation.name == "cen_scan" and self._repeat_cen_scan(operation):
                reference, datasets = self._scan_inputs(operation)
                if datasets:
                    paths.append(workspace_join(self.server_dir, f"cen/chr_{chromosome}/marks.tsv"))
                if reference:
                    # No library entry: the scanner emits only TSV headers.
                    if not any(row.get("chr_name") in ("*", chromosome) for row in self._read_tsv("cen/reference.tsv")):
                        continue
                    paths.append(operation / "reference.coords.tsv")
                if not datasets:
                    continue
                coords = sorted(operation.glob("dataset_*.coords.tsv"))
                if not coords:
                    raise OrchestrationContractError(f"centromere scan outputs are missing: {operation}")
                paths.extend(coords)
                continue
            paf_paths = sorted(operation.glob("result*.paf"))
            if not paf_paths:
                raise OrchestrationContractError(
                    f"alignment output is missing for chromosome operation: {operation}"
                )
            paths.extend(paf_paths)
            if operation.name == "cen_scan":
                paths.append(workspace_join(self.server_dir, f"cen/chr_{chromosome}/marks.tsv"))
        return paths


# Compatibility constants; persisted values remain unchanged.
GRT_WORKFLOW = LGZ_WORKFLOW
GRT_STAGE_MAP = LGZ_STAGE_MAP


def main() -> None:
    """Run a manual q0 chromosome command against a pre-execution input snapshot.

    The adaptive runner commits the same checkpoint after all leaf tasks succeed.
    This entrypoint keeps prepare.sh's printed per-stage commands equivalent.
    """
    import argparse
    import subprocess
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--run-q0-chr", required=True)
    args = parser.parse_args()
    # Match the ordinary plan's name restrictions before constructing a path.
    try:
        from run_orchestration import q0_chromosome_unit_id
    except ModuleNotFoundError:
        from .run_orchestration import q0_chromosome_unit_id
    try:
        unit = q0_chromosome_unit_id(args.run_q0_chr)
        manager = OuterCheckpointManager(args.server_dir)
        prepared = manager.prepare(unit, f"runs/chr_{args.run_q0_chr}/q0_command.sh")
        assert prepared is not None
        run_dir = workspace_join(manager.server_dir, f"runs/chr_{args.run_q0_chr}")
        result = subprocess.run(["bash", str(run_dir / "q0_generated_command.sh")], cwd=run_dir)
        if result.returncode:
            raise SystemExit(result.returncode if result.returncode > 0 else 128 - result.returncode)
        manager.commit(prepared)
    except (OSError, ValueError, OrchestrationContractError) as exc:
        parser.exit(1, f"q0 alignment checkpoint failed: {exc}\n")


if __name__ == "__main__":
    main()
