"""Project Full/Light: one LGZ payload plus independent automatic version descriptors.

v1: Gap-only legacy project delivery (`gpm_grt_app_project_v1`).
v2: Unified Gap + Telomere project delivery (`gpm_grt_app_project_v2`) sharing one
canonical generation descriptor D across Full, Light, and `<prefix>.auto.patch.zip`.
"""
from __future__ import annotations

import hashlib
import json
import re
import zipfile

from project_auto_patch import INDEX as PATCH_INDEX, SCHEMA as PATCH_SCHEMA
from refinement_commit import PublicationError, read_json
from refinement_policy import (
    DEFAULT_POLICY_ID,
    GENERATION_SCHEMA,
    canonical_utf8_json,
    generation_id,
)
from refinement_reports import safe_file
from refinement_tools import fingerprint
from run_orchestration import sha256_file
try:
    from runtime_verification import strict_verify, verify_sealed_file
except ModuleNotFoundError:
    from .runtime_verification import strict_verify, verify_sealed_file

SCHEMA = "cgat.project-delivery"
VERSION_DIR = "project_versions"
INDEX = f"{VERSION_DIR}/index.json"
APP = "metadata/grt_app_manifest.json"
FINAL_PATH = "metadata/grt_final_path.json"
WORKFLOW_V1 = "gpm_grt_app_project_v1"
WORKFLOW_V2 = "gpm_grt_app_project_v2"


def _encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def generation(baseline, variants):
    """Legacy v1 generation hash."""
    return fingerprint({"schema": SCHEMA, "schema_version": 1, "baseline": baseline, "variants": variants})


def generation_v2(descriptor):
    """Canonical v2 generation hash: sha256(canonical_utf8_json(D))."""
    return generation_id(descriptor)


def _checked_hash(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise PublicationError("invalid object digest in project delivery")
    return value


def _staging_origin(staging, app, final_origin):
    if app.get("schema_version") == "6":
        from backbone_entry import entry, origin
        fields = origin(staging)
        cfg = entry(staging)
        if any(app.get(k) != v or final_origin.get(k) != v for k, v in fields.items()):
            raise PublicationError("Project baseline lost backbone entry binding")
        return {
            "mode": cfg["entry_mode"],
            "backbone_mode": cfg["backbone_mode"],
            "reference_mode": cfg["reference_mode"],
            "backbone_entry": fields["backbone_entry"],
            "working_axis": cfg["working_axis"],
            "comparison": cfg["comparison"],
        }, fields
    return {
        "mode": "A",
        "backbone_mode": "reference_guided",
        "reference_mode": "reference",
    }, {}


def baseline_only_descriptor(baseline, app_base_sha, origin_desc, fallbacks=None):
    return {
        "schema": GENERATION_SCHEMA,
        "policy_id": DEFAULT_POLICY_ID,
        "baseline": baseline,
        "baseline_app_path": app_base_sha,
        "origin": origin_desc,
        **({"public_fallbacks": fallbacks} if fallbacks else {}),
        "gap_variants": {},
        "tel_versions": {},
        "active_versions": {},
        "attempts": {
            "gap": {"batch_id": None, "status": None, "tools": {}},
            "tel": {"batch_id": None, "parent_id": None, "parent_tx": None, "status": "not_requested", "tools": {}},
        },
    }


def _copy_archive_objects(archive, staging, output, withheld, candidates, expected_all):
    locators = {}
    (output / "objects").mkdir()
    seen_objects = set()
    for entry in archive.infolist():
        if entry.filename == PATCH_INDEX:
            continue
        sha = _checked_hash(entry.filename.removeprefix("objects/"))
        if entry.filename != "objects/" + sha or sha in seen_objects:
            raise PublicationError("invalid or duplicate project version object")
        seen_objects.add(sha)
        if sha in withheld:
            continue
        if sha in candidates:
            locators[sha] = candidates[sha]
            continue
        name = f"{VERSION_DIR}/objects/{sha}"
        digest = hashlib.sha256()
        with archive.open(entry) as src, (staging / name).open("xb") as dst:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(block)
                dst.write(block)
        if digest.hexdigest() != sha:
            raise PublicationError("incorrect project version object content")
        locators[sha] = name
    if expected_all is not None and seen_objects != expected_all:
        raise PublicationError("automatic patch archive objects disagree with declared descriptor closure")
    return locators


def _match_staged_candidate(archive, staging, name, sha, checked_names, known_hashes, use_known):
    if name == APP or not (staging / name).is_file():
        return False
    target = safe_file(staging, name)
    try:
        expected_size = archive.getinfo("objects/" + sha).file_size
    except KeyError:
        expected_size = None
    if expected_size is not None and target.stat().st_size != expected_size:
        return False
    if name not in checked_names:
        known = known_hashes.get(name) if (use_known and known_hashes) else None
        if isinstance(known, str) and re.fullmatch("[0-9a-f]{64}", known):
            checked_names[name] = known
        else:
            checked_names[name] = sha256_file(target)
    return checked_names[name] == sha


def project_payload(
    staging,
    mode,
    baseline,
    patch=None,
    *,
    patch_sha=None,
    reference_sources=None,
    known_hashes=None,
    patch_stamp=None,
    fallbacks=None,
):
    """Extend an isolated LGZ staging tree (NOT a live workspace or its source files)."""
    if mode not in ("full", "light"):
        raise PublicationError("invalid project package kind")
    app_path = safe_file(staging, APP)
    app = read_json(app_path)
    app_base = safe_file(staging, FINAL_PATH)
    final_origin = read_json(app_base)
    if (app.get("fasta_available") is not (mode == "full") or "project_delivery" in app
            or app.get("q4_artifact_sha256") != _checked_hash(baseline["assembly_sha256"])
            or fingerprint(final_origin) != app.get("final_path_sha256")):
        raise PublicationError("project payload is not the requested immutable LGZ baseline and mode")
    _checked_hash(baseline["final_path_sha256"])
    output = staging / VERSION_DIR
    output.mkdir(exist_ok=False)
    origin_desc, backbone_fields = _staging_origin(staging, app, final_origin)
    use_known = not strict_verify()
    known_app_base = known_hashes.get(FINAL_PATH) if (use_known and known_hashes) else None
    if isinstance(known_app_base, str) and re.fullmatch("[0-9a-f]{64}", known_app_base):
        app_base_sha = known_app_base
    else:
        app_base_sha = sha256_file(app_base)

    if patch is not None:
        expected_patch_sha = _checked_hash(patch_sha)
        if patch.is_symlink():
            raise PublicationError("project delivery requires the committed automatic patch")
        if use_known and patch_stamp is not None:
            if not verify_sealed_file(
                patch,
                expected_patch_sha,
                stamp=patch_stamp,
                allow_symlink=False,
                check_header=True,
                hasher=sha256_file,
            ):
                raise PublicationError("project delivery requires the committed automatic patch")
        elif sha256_file(patch) != expected_patch_sha:
            raise PublicationError("project delivery requires the committed automatic patch")
        with zipfile.ZipFile(patch) as archive:
            index = json.loads(archive.read(PATCH_INDEX).decode("utf-8"))
            if index.get("schema") != PATCH_SCHEMA:
                raise PublicationError("unrecognized automatic patch schema")
            version = index.get("schema_version")
            if version == 1:
                v1_baseline = {"final_path_sha256": baseline["final_path_sha256"], "assembly_sha256": baseline["assembly_sha256"]}
                if index.get("baseline") != v1_baseline or index.get("baseline_app_path") != app_base_sha:
                    raise PublicationError("automatic versions do not match the project LGZ payload")
                candidates = {index["baseline_app_path"]: FINAL_PATH}
                variants = index["variants"]
                # Light packages still omit raw assembly/reference FASTAs, but embed the small
                # automatic refinement sequence objects so App imports are self-contained.
                withheld = set()
                checked_names = {}
                for variant in variants.values():
                    light = json.loads(archive.read("objects/" + _checked_hash(variant["light_manifest"])))
                    for name, sha in light["files"].items():
                        if sha not in candidates and _match_staged_candidate(
                            archive, staging, name, sha, checked_names, known_hashes, use_known
                        ):
                            candidates[sha] = name
                locators = _copy_archive_objects(archive, staging, output, withheld, candidates, None)
                manifest = {
                    "schema": SCHEMA,
                    "schema_version": 1,
                    "mode": mode,
                    "baseline": v1_baseline,
                    "generation": generation(v1_baseline, variants),
                    "baseline_app_path": app_base_sha,
                    "variants": variants,
                    "objects": locators,
                    "omitted_sequences": sorted(withheld),
                }
                manifest.update(backbone_fields)
                workflow = WORKFLOW_V1
                delivery_seal = {"index": INDEX, "sha256": None, "generation": manifest["generation"]}
            elif version == 2:
                descriptor = index.get("descriptor")
                if not isinstance(descriptor, dict) or generation_v2(descriptor) != index.get("generation"):
                    raise PublicationError("automatic patch v2 generation descriptor mismatch")
                if (descriptor.get("baseline") != baseline
                        or descriptor.get("baseline_app_path") != app_base_sha
                        or descriptor.get("origin") != origin_desc):
                    raise PublicationError("automatic versions v2 do not match the project LGZ payload or origin")
                candidates = {app_base_sha: FINAL_PATH}
                checked_names = {}
                required_meta = {baseline["final_path_sha256"], app_base_sha}
                all_sequences = set()
                for variant in (descriptor.get("gap_variants") or {}).values():
                    lm_sha = _checked_hash(variant["light_manifest"])
                    required_meta.add(lm_sha)
                    light = json.loads(archive.read("objects/" + lm_sha).decode("utf-8"))
                    for name, sha in light["files"].items():
                        _checked_hash(sha)
                        required_meta.add(sha)
                        if sha not in candidates and _match_staged_candidate(
                            archive, staging, name, sha, checked_names, known_hashes, use_known
                        ):
                            candidates[sha] = name
                    for seq_sha in variant["accepted_sequence_objects"]:
                        all_sequences.add(_checked_hash(seq_sha))
                for tver in (descriptor.get("tel_versions") or {}).values():
                    for field in ("version_object", "anchor_certificate", "candidate_rows"):
                        required_meta.add(_checked_hash(tver[field]))
                    for seq_sha in tver["accepted_sequence_objects"]:
                        all_sequences.add(_checked_hash(seq_sha))
                if required_meta.intersection(all_sequences):
                    raise PublicationError("role collision between sequence and metadata objects in project delivery")
                # Light packages still omit raw assembly/reference FASTAs, but embed the small
                # automatic refinement sequence objects so App imports are self-contained.
                withheld = set()
                locators = _copy_archive_objects(
                    archive, staging, output, withheld, candidates, required_meta | all_sequences
                )
                manifest = {
                    "schema": SCHEMA,
                    "schema_version": 2,
                    "mode": mode,
                    "generation": index["generation"],
                    "descriptor": descriptor,
                    "objects": locators,
                    "omitted_sequences": sorted(withheld),
                }
                manifest.update(backbone_fields)
                workflow = WORKFLOW_V2
                delivery_seal = {"index": INDEX, "sha256": None, "generation": manifest["generation"], "schema_version": 2}
            else:
                raise PublicationError(f"unsupported automatic patch schema_version: {version!r}")
    else:
        if patch_sha is not None:
            raise PublicationError("project delivery is missing its automatic patch")
        if "final_path_file_sha256" in baseline:
            descriptor = baseline_only_descriptor(baseline, app_base_sha, origin_desc, fallbacks)
            gen = generation_v2(descriptor)
            manifest = {
                "schema": SCHEMA,
                "schema_version": 2,
                "mode": mode,
                "generation": gen,
                "descriptor": descriptor,
                "objects": {},
                "omitted_sequences": [],
            }
            manifest.update(backbone_fields)
            workflow = WORKFLOW_V2
            delivery_seal = {"index": INDEX, "sha256": None, "generation": gen, "schema_version": 2}
        else:
            manifest = {
                "schema": SCHEMA,
                "schema_version": 1,
                "mode": mode,
                "baseline": baseline,
                "generation": generation(baseline, {}),
                "baseline_app_path": app_base_sha,
                "variants": {},
                "objects": {},
                "omitted_sequences": [],
            }
            manifest.update(backbone_fields)
            workflow = WORKFLOW_V1
            delivery_seal = {"index": INDEX, "sha256": None, "generation": manifest["generation"]}

    ref = staging / "metadata/project_reference_sources.json"
    if reference_sources is not None:
        # Extend only the isolated generation; never alter the immutable LGZ staging inventory.
        with ref.open("xb") as stream:
            stream.write(_encoded(reference_sources))
        manifest["reference_sources_sha256"] = sha256_file(safe_file(staging, "metadata/project_reference_sources.json"))
    index_bytes = canonical_utf8_json(manifest) + b"\n" if manifest["schema_version"] == 2 else _encoded(manifest)
    (staging / INDEX).write_bytes(index_bytes)
    delivery_seal["sha256"] = sha256_file(staging / INDEX)
    # Old single-result / v1 readers must fail closed on v2 project archives.
    app["workflow"] = workflow
    app["project_delivery"] = delivery_seal
    # The rest of staging may safely share inodes with the original LGZ tree.
    # Replace, rather than overwrite, its manifest.
    app_path.unlink()
    with app_path.open("xb") as stream:
        stream.write(_encoded(app))
    return manifest
