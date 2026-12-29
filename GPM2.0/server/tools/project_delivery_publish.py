"""Publish one named Full/Light generation (and, if present, its automatic patch).

An interrupted rename is rolled back under the workspace lock. Only the durable
receipt declares a new generation committed. Manual files are never enumerated,
renamed or included in this transaction.
"""
from __future__ import annotations

import contextlib
import json
import os

try:
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        load_donor_freeze_seal,
        load_stage_checkpoint_seal,
        output_header,
        resolve_sealed_sha256,
        stat_stamp_matches,
        strict_verify,
    )
except ModuleNotFoundError:
    from .runtime_verification import (
        FAST_STAT_MIN_BYTES,
        load_donor_freeze_seal,
        load_stage_checkpoint_seal,
        output_header,
        resolve_sealed_sha256,
        stat_stamp_matches,
        strict_verify,
    )
from pathlib import Path
import re
import shutil
import tempfile
import uuid
import zipfile

from delivery_archive import archive_options, create_archive
from project_auto_patch import INDEX as PATCH_INDEX, _origin_descriptor
from project_delivery import (
    FINAL_PATH,
    INDEX,
    VERSION_DIR,
    baseline_only_descriptor,
    generation,
    generation_v2,
    project_payload,
)
from refinement_commit import PublicationError, inventory, layout_and_lock, read_json
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from server_report import _final_report_files, _stage_final_report, _validate_delivery_archive
from workspace_layout import logical_relative
from workspace_migration import durable_json, ensure_directory, sync_directories

HOME = ".runtime/refinement/project-delivery"
SCHEMA = "cgat.project-delivery-publication"


def _identity(path, record=None):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise PublicationError(f"expected a regular project delivery file: {path}")
    if not strict_verify() and record and path.exists():
        st = path.stat()
        if (st.st_size, st.st_mtime_ns) == (record.get("size_bytes"), record.get("mtime_ns")):
            return record["sha256"]
    return sha256_file(path) if path.exists() else None


def _recover_identity(path, *records):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise PublicationError(f"expected a regular project delivery file: {path}")
    if not path.exists():
        return None
    if not strict_verify():
        st = path.stat()
        matched = {
            record["sha256"]
            for record in records
            if isinstance(record, dict)
            and (st.st_size, st.st_mtime_ns) == (record.get("size_bytes"), record.get("mtime_ns"))
            and isinstance(record.get("sha256"), str)
        }
        if len(matched) == 1:
            return next(iter(matched))
    return sha256_file(path)


def _verify_backup(source: Path, expected_sha: str, record=None) -> bool:
    if source.is_symlink() or not source.is_file():
        return False
    if not strict_verify() and isinstance(record, dict):
        expected_size = record.get("size_bytes")
        if isinstance(expected_size, int) and not isinstance(expected_size, bool) and expected_size >= 0:
            return source.stat().st_size == expected_size
    return _identity(source) == expected_sha


def _names(layout, fmt):
    if fmt not in ("zip", "tar.gz") or not layout.result_prefix:
        raise PublicationError("invalid project delivery format or layout")
    prefix = layout.result_prefix
    return {"full": f"{prefix}.full.{fmt}", "light": f"{prefix}.light.{fmt}", "auto": f"{prefix}.auto.patch.zip"}


def _checked_receipt(proof, names):
    if not proof:
        return {}
    files = proof.get("files", {})
    if (proof.get("schema") != SCHEMA or proof.get("schema_version") not in (1, 2)
            or set(files) not in ({"full", "light"}, set(names))
            or not re.fullmatch(r"[0-9a-f]{64}", proof.get("generation", ""))):
        raise PublicationError("invalid project delivery receipt")
    for key, item in files.items():
        if item.get("file") != names[key] or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise PublicationError("project delivery receipt has a different name, format or digest")
    return {key: row["sha256"] for key, row in files.items()}


def _recover(home, dest, names):
    pointer = home / "committed.json"
    prior = read_json(pointer) if pointer.exists() or pointer.is_symlink() else {}
    actual = _checked_receipt(prior, names)
    journal = home / "publishing.json"
    if journal.exists() or journal.is_symlink():
        tx = read_json(journal)
        if not re.fullmatch(r"[0-9a-f]{32}", tx["id"]) or prior not in (tx["old"], tx["new"]):
            raise PublicationError("unrecognized interrupted project publication")
        backup = home / tx["id"]
        if backup.is_symlink() or not backup.is_dir():
            raise PublicationError("missing project recovery directory")
        new = _checked_receipt(tx["new"], names)
        old = _checked_receipt(tx["old"], names)
        old_files = (tx.get("old") or {}).get("files", {})
        new_files = (tx.get("new") or {}).get("files", {})
        if prior != tx["new"]:
            for key, name in names.items():
                target = dest / name
                seen = _recover_identity(target, old_files.get(key), new_files.get(key))
                if seen == old.get(key):
                    continue
                if seen != new.get(key) or seen is None:
                    raise PublicationError(f"project archive changed during recovery: {name}")
                if key in old:
                    source = backup / key
                    if not _verify_backup(source, old[key], old_files.get(key)):
                        raise PublicationError("old project archive backup does not verify")
                    # Keep the recovery inode available even if another crash interrupts rollback.
                    with tempfile.TemporaryDirectory(dir=backup) as tmp:
                        replacement = Path(tmp) / "old"
                        os.link(source, replacement)
                        os.replace(replacement, target)
                else:
                    target.unlink()
                sync_directories(dest)
        for key, name in names.items():
            if _identity(dest / name, (prior or {}).get("files", {}).get(key)) != actual.get(key):
                raise PublicationError(f"cannot close recovery with a changed project archive: {name}")
        journal.unlink()
        sync_directories(home)
        shutil.rmtree(backup)
        return prior
    for key, name in names.items():
        if _identity(dest / name, (prior or {}).get("files", {}).get(key)) != actual.get(key):
            raise PublicationError(f"unowned, missing or changed project delivery: {name}")
    return prior


def _rows(dest, proof):
    return [{**proof["files"][key], "path": str(dest / proof["files"][key]["file"])} for key in ("full", "light")]


def _record_tel_projection(layout, tel_batch, key, files):
    if not tel_batch:
        return
    receipt_path = layout.path(f".runtime/telomere/projection/{tel_batch}.json")
    ensure_directory(receipt_path.parent)
    durable_json(
        receipt_path,
        {
            "schema": "cgat.telomere-projection.v1",
            "batch": tel_batch,
            "generation": key,
            "auto_patch_sha256": files.get("auto", {}).get("sha256"),
            "files": {mode: row["sha256"] for mode, row in files.items()},
        },
    )


def _stage_tree_stats(directory: Path) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for path in sorted(Path(directory).rglob("*")):
        if path.is_symlink():
            raise PublicationError("publication tree cannot contain symlinks")
        if path.is_file():
            st = path.stat()
            stats[path.relative_to(directory).as_posix()] = (st.st_size, st.st_mtime_ns)
    return stats


def _sealed_stage_inventory(layout, stage: Path, freeze_seal, finalize_seal) -> dict[str, str]:
    """Compute exact {rel: sha256} map while reusing verified upstream seals for >=1 MiB copies."""
    if strict_verify():
        return inventory(stage)["files"]
    precomputed: dict[str, str] = {}
    for path in sorted(Path(stage).rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        st = path.stat()
        if st.st_size < FAST_STAT_MIN_BYTES:
            continue
        rel = path.relative_to(stage).as_posix()
        # Check whether the staged file matches a sealed workspace source (by copy2 mtime_ns + size).
        src = layout.path(rel)
        if not src.is_file():
            continue
        src_resolved = src.resolve()
        expected_sha = None
        expected_stamp = None
        if finalize_seal is not None and src_resolved in finalize_seal["output_hashes"]:
            expected_sha = finalize_seal["output_hashes"][src_resolved]
            expected_stamp = finalize_seal["output_stamps"].get(src_resolved)
        elif finalize_seal is not None and src_resolved in finalize_seal["input_hashes"]:
            expected_sha = finalize_seal["input_hashes"][src_resolved]
            expected_stamp = finalize_seal["input_stamps"].get(src_resolved)
        elif freeze_seal is not None:
            if src_resolved in freeze_seal["input_hashes"]:
                expected_sha = freeze_seal["input_hashes"][src_resolved]
                expected_stamp = freeze_seal["input_stamps"].get(src_resolved)
            elif src_resolved in freeze_seal["output_hashes"]:
                expected_sha = freeze_seal["output_hashes"][src_resolved]
                expected_stamp = freeze_seal["output_stamps"].get(src_resolved)
        if expected_sha is None:
            continue
        src_st = src.stat()
        if (src_st.st_size, src_st.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            continue
        if expected_stamp is not None and not stat_stamp_matches(src, expected_stamp):
            continue
        try:
            output_header(path)
        except (OSError, ValueError):
            continue
        precomputed[rel] = expected_sha
    return inventory(stage, precomputed=precomputed)["files"]


def publish_pair(root, lock, stages, patch, patch_sha):
    layout = layout_and_lock(root, lock)
    if not layout.project_delivery:
        raise PublicationError("project generation publishing is not enabled on this workspace")
    fmt, threads = archive_options(layout.root)
    names = _names(layout, fmt)
    dest, home = layout.path("07_delivery"), layout.path(HOME)
    for directory in (dest, home):
        ensure_directory(directory)
    prev = _recover(home, dest, names)
    baseline_receipt = read_json(layout.path(".runtime/refinement/lgz_baseline.json"))
    path = layout.path("metadata/grt_final_path.json")
    if (baseline_receipt.get("state") != "committed" or _identity(path) != baseline_receipt["binding"]["final_path_sha256"]):
        raise PublicationError("project deliveries require a committed immutable LGZ baseline")
    final_path = read_json(path)
    baseline = {
        "final_path_sha256": fingerprint(final_path),
        "final_path_file_sha256": baseline_receipt["binding"]["final_path_sha256"],
        "assembly_sha256": baseline_receipt["binding"]["assembly_sha256"],
    }
    if set(stages) != {"full", "light"}:
        raise PublicationError("both project delivery stages are required")

    gap_variants = {}
    tel_versions = {}
    tel_batch = None
    patch_stamp = None
    key = None
    if patch is not None:
        if _identity(patch, (prev or {}).get("files", {}).get("auto")) != patch_sha or not patch_sha:
            raise PublicationError("project delivery automatic patch identity changed")
        patch_st = patch.stat()
        patch_stamp = [patch_st.st_size, patch_st.st_mtime_ns]
        with zipfile.ZipFile(patch) as archive:
            patch_index = json.loads(archive.read(PATCH_INDEX).decode("utf-8"))
        version = patch_index.get("schema_version")
        if version == 2:
            descriptor = patch_index.get("descriptor") or {}
            if descriptor.get("baseline") != baseline or generation_v2(descriptor) != patch_index.get("generation"):
                raise PublicationError("automatic patch v2 belongs to another LGZ job or is corrupted")
            key = patch_index["generation"]
            gap_variants = descriptor.get("gap_variants") or {}
            tel_versions = descriptor.get("tel_versions") or {}
            tel_batch = (descriptor.get("attempts") or {}).get("tel", {}).get("batch_id")
        elif version == 1:
            v1_baseline = {"final_path_sha256": baseline["final_path_sha256"], "assembly_sha256": baseline["assembly_sha256"]}
            if patch_index.get("baseline") != v1_baseline:
                raise PublicationError("automatic patch belongs to another LGZ job")
            gap_variants = patch_index["variants"]
            key = generation(v1_baseline, gap_variants)
        else:
            raise PublicationError(f"unsupported automatic patch schema_version: {version!r}")
    elif patch_sha is not None or prev and "auto" in prev["files"]:
        raise PublicationError("missing previously committed automatic patch")

    # Report timestamps do not make a new scientific generation. Baseline input/metadata
    # drift, however, cannot be silently adopted under the old immutable version.
    freeze_seal = load_donor_freeze_seal(layout.root, hasher=sha256_file) if not strict_verify() else None
    finalize_seal = load_stage_checkpoint_seal(layout.root, "finalize", hasher=sha256_file) if not strict_verify() else None
    stage_stats_before = {mode: _stage_tree_stats(stage) for mode, stage in stages.items()} if not strict_verify() else None
    stage_inventories = {
        mode: _sealed_stage_inventory(layout, stage, freeze_seal, finalize_seal)
        for mode, stage in stages.items()
    }
    # Bind the staged sequence itself, not just its declared manifest digest.
    if stage_inventories["full"].get(logical_relative(final_path["q4_relpath"])) != baseline["assembly_sha256"]:
        raise PublicationError("staged LGZ assembly does not match the committed baseline")
    inputs = {mode: fingerprint(inv) for mode, inv in stage_inventories.items()}
    fallbacks = None
    if key is None:
        from job_final_catalog import public_fallbacks
        fallbacks = public_fallbacks(layout)
        app_base_sha = (
            stage_inventories["full"][FINAL_PATH]
            if (not strict_verify() and FINAL_PATH in stage_inventories["full"])
            else sha256_file(stages["full"] / FINAL_PATH)
        )
        key = generation_v2(baseline_only_descriptor(baseline, app_base_sha, _origin_descriptor(layout), fallbacks))
    if prev and prev["generation"] == key:
        if prev["inputs"] != inputs:
            raise PublicationError("LGZ delivery payload changed since this job was published")
        if patch_sha != prev["files"].get("auto", {}).get("sha256"):
            raise PublicationError("automatic patch bytes differ for a published generation")
        _record_tel_projection(layout, tel_batch, key, prev["files"])
        return _rows(dest, prev)

    from server_source_identity import read_rows
    reference_sources = {
        row["reference_chr_name"]: resolve_sealed_sha256(
            layout.path(row["fasta_relpath"]), seal=freeze_seal, hasher=sha256_file
        )
        for row in read_rows(layout.path("metadata/reference_chr_locator.tsv"))
    }
    report, report_files, required = _final_report_files(layout.root)
    members = {f"{layout.root.name}/report/{p.relative_to(report).as_posix()}" for p in required}
    members.add(f"{layout.root.name}/{INDEX}")
    files = {}
    with tempfile.TemporaryDirectory(dir=home, prefix="build-") as tmp:
        pending = Path(tmp)
        for mode in ("full", "light"):
            stage = stages[mode]
            if stage.name != layout.root.name or (stage / VERSION_DIR).exists() or (stage / "report").exists():
                raise PublicationError("invalid LGZ staging for project publication")
            with tempfile.TemporaryDirectory(dir=pending) as scratch:
                staged = Path(scratch) / layout.root.name
                shutil.copytree(stage, staged, copy_function=os.link, symlinks=True)
                manifest = project_payload(
                    staged,
                    mode,
                    baseline,
                    patch,
                    patch_sha=patch_sha,
                    reference_sources=reference_sources,
                    known_hashes=stage_inventories[mode] if not strict_verify() else None,
                    patch_stamp=patch_stamp if not strict_verify() else None,
                    fallbacks=fallbacks,
                )
                if manifest["generation"] != key:
                    raise PublicationError("Full and Light do not represent the same project generation")
                _stage_final_report(layout.root, staged, report, report_files)
                archive = pending / names[mode]
                sha = create_archive(staged, archive, fmt, threads)
                proof = _validate_delivery_archive(archive, members, fmt, sha)
                files[mode] = {"file": names[mode], "size_bytes": archive.stat().st_size, "sha256": proof.sha256, "mtime_ns": archive.stat().st_mtime_ns}
        if patch is not None:
            os.link(patch, pending / names["auto"])
            patch_st = patch.stat()
            files["auto"] = {
                "file": names["auto"],
                "size_bytes": patch_st.st_size,
                "sha256": patch_sha,
                "mtime_ns": patch_st.st_mtime_ns,
            }
        if strict_verify():
            if {m: fingerprint(inventory(s)["files"]) for m, s in stages.items()} != inputs:
                raise PublicationError("LGZ staging changed during project archive construction")
        elif {m: _stage_tree_stats(s) for m, s in stages.items()} != stage_stats_before:
            raise PublicationError("LGZ staging changed during project archive construction")
        for mode, row in files.items():
            file = pending / names[mode]
            if _identity(file, row) != row["sha256"]:
                raise PublicationError("prepared project archive changed before publishing")
            with file.open("rb") as stream:
                os.fsync(stream.fileno())
        layout_and_lock(root, lock)
        current = _recover(home, dest, names)
        if current != prev:
            raise PublicationError("project delivery changed during construction")
        next_proof = {
            "schema": SCHEMA,
            "schema_version": 2,
            "generation": key,
            "inputs": inputs,
            "files": files,
            "tools": {tool: {k: v[k] for k in ("run_id", "light_manifest")} for tool, v in gap_variants.items()},
            "tel_versions": {
                vsha: {k: v[k] for k in ("tool", "original_key", "batch", "attempt")}
                for vsha, v in tel_versions.items()
            },
            "tel_batch": tel_batch,
        }
        txid = uuid.uuid4().hex
        backup = home / txid
        ensure_directory(backup)
        for mode, row in prev.get("files", {}).items():
            os.link(dest / row["file"], backup / mode)
        sync_directories(backup, home)
        durable_json(home / "publishing.json", {"id": txid, "old": prev, "new": next_proof})
        try:
            for mode in files:
                target = dest / names[mode]
                if mode in prev.get("files", {}):
                    if _identity(target, prev["files"][mode]) != prev["files"][mode]["sha256"]:
                        raise PublicationError("project archive changed during replacement")
                    os.replace(pending / names[mode], target)
                else:
                    os.link(pending / names[mode], target)
                sync_directories(dest)
            if any(_identity(dest / names[m], row) != row["sha256"] for m, row in files.items()):
                raise PublicationError("project delivery did not verify before commit")
            durable_json(home / "committed.json", next_proof)
        except Exception:
            _recover(home, dest, names)
            raise
        (home / "publishing.json").unlink()
        sync_directories(home)
        shutil.rmtree(backup)
        _record_tel_projection(layout, tel_batch, key, files)
        return _rows(dest, next_proof)


def publish_current(root, lock, *, runner_staging=False):
    """Runner and standalone refinement share one writer and the same workspace lock."""
    from delivery_archive import delivery_staging_path
    from lgz_app_package import build, _derive_light, _pair_inventory
    from project_auto_patch import patch_path, publish_auto_patch

    layout = layout_and_lock(root, lock)
    patch_sha = publish_auto_patch(layout.root, lock)
    patch = patch_path(layout) if patch_sha else None
    if runner_staging:
        stages = {mode: delivery_staging_path(layout.root, mode) for mode in ("full", "light")}
        rows = publish_pair(layout.root, lock, stages, patch, patch_sha)
        # These are exact private builder-owned trees, not the workspace or user archives.
        for stage in stages.values():
            shutil.rmtree(stage)
            with contextlib.suppress(OSError):
                stage.parent.rmdir()
        with contextlib.suppress(OSError):
            stages["full"].parent.parent.rmdir()
        return rows
    home = layout.path(HOME)
    ensure_directory(home)
    with tempfile.TemporaryDirectory(prefix="projection-", dir=home) as tmp:
        stages = {mode: Path(tmp) / mode / layout.root.name for mode in ("full", "light")}
        build(layout.root, stages["full"], True, standalone_delivery=True)
        _derive_light(stages["full"], stages["light"], _pair_inventory(stages["full"]))
        return publish_pair(layout.root, lock, stages, patch, patch_sha)


def publish_standalone(root):
    from run_all_runner import WorkspaceLock, new_run_id
    root = Path(root).resolve()
    lock = WorkspaceLock(root, new_run_id())
    lock.acquire()
    try:
        return publish_current(root, lock)
    finally:
        lock.release()


def _committed_links(layout):
    home = layout.path(HOME)
    pointer = home / "committed.json"
    journal = home / "publishing.json"
    if journal.exists() or journal.is_symlink() or not pointer.exists():
        return None, {}
    proof = read_json(pointer)
    names = _names(layout, archive_options(layout.root)[0])
    hashes = _checked_receipt(proof, names)
    for mode in hashes:
        target = layout.path("07_delivery/" + names[mode])
        if target.is_symlink() or not target.is_file() or target.stat().st_size != proof["files"][mode]["size_bytes"]:
            return None, {}
    return proof, {m: "07_delivery/" + names[m] for m in hashes}


def auto_delivery_links(layout):
    """Return committed Full/Light/auto links, or {} while publishing is in progress."""
    _, links = _committed_links(layout)
    return links


def tool_links(layout, tool, run_id, light_manifest):
    """Resolve a whole-project pair only if this exact Gap tool generation went into it."""
    proof, links = _committed_links(layout)
    if not proof or proof.get("tools", {}).get(tool) != {"run_id": run_id, "light_manifest": light_manifest}:
        return {}
    return links


def tel_links(layout, batch, version_sha=None):
    """Resolve a whole-project pair only if this exact Tel batch/version went into it."""
    proof, links = _committed_links(layout)
    if not proof:
        return {}
    if version_sha is not None:
        if version_sha not in (proof.get("tel_versions") or {}):
            return {}
        return links
    if proof.get("tel_batch") != batch:
        return {}
    return links
