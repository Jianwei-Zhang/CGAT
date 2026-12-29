"""Journaled publication of one tool's final, report and both App deliveries.

The receipt is the commit point across three physical directories. Readers must
not infer completion from directory existence. The caller holds WorkspaceLock
and supplies the versioned App-delivery validator; no public CLI bypass exists.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import threading
import uuid

try:
    from workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES
    from workspace_migration import durable_json, ensure_directory, rename_synced, sync_directories
    from run_orchestration import sha256_file as digest
    from runtime_verification import stat_identity, strict_verify, verify_sealed_file
except ModuleNotFoundError:
    from .workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES
    from .workspace_migration import durable_json, ensure_directory, rename_synced, sync_directories
    from .run_orchestration import sha256_file as digest
    from .runtime_verification import stat_identity, strict_verify, verify_sealed_file

SCHEMA = "cgat.refinement-commit"
AREAS = ("final", "report", "delivery")
FAST_VERIFY_MIN_BYTES = 16 << 20
_COMMITTED_STAMPS_LIMIT = 64
_COMMITTED_STAMPS: OrderedDict[str, tuple[dict, dict]] = OrderedDict()
_COMMITTED_STAMPS_LOCK = threading.RLock()


def _remember_committed_stamps(transaction, source_stamps, installed):
    with _COMMITTED_STAMPS_LOCK:
        _COMMITTED_STAMPS[transaction] = (
            {area: dict(vals) for area, vals in source_stamps.items()},
            {area: dict(vals) for area, vals in installed.items()},
        )
        _COMMITTED_STAMPS.move_to_end(transaction)
        while len(_COMMITTED_STAMPS) > _COMMITTED_STAMPS_LIMIT:
            _COMMITTED_STAMPS.popitem(last=False)


def _get_committed_stamps(transaction):
    with _COMMITTED_STAMPS_LOCK:
        entry = _COMMITTED_STAMPS.get(transaction)
        if entry is not None:
            _COMMITTED_STAMPS.move_to_end(transaction)
        return entry


def _forget_committed_stamps(transaction):
    with _COMMITTED_STAMPS_LOCK:
        _COMMITTED_STAMPS.pop(transaction, None)


class PublicationError(ValueError):
    pass


def layout_and_lock(root, lock):
    root = Path(root).resolve()
    layout = WorkspaceLayout.detect(root)
    if (layout.version != 2 or lock is None or not lock.acquired or lock.for_migration
            or lock.server_dir.resolve() != root or lock.state_dir != layout.path(".run_all")
            or lock._existing_owner() != lock.owner):
        raise PublicationError("refinement publication requires the held numbered-workspace lock")
    return layout


def _entries(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise PublicationError("publication tree is missing or symlinked: " + str(directory))
    for path in sorted(directory.rglob("*")):
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise PublicationError("publication tree cannot contain symlinks")
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            raise PublicationError("publication tree contains a non-regular entry")
        yield path.relative_to(directory).as_posix(), path, st


def inventory(directory, *, precomputed=None, capture=None):
    known = precomputed or {}
    files, directories = {}, []
    for rel, path, st in _entries(Path(directory)):
        if stat.S_ISDIR(st.st_mode):
            directories.append(rel)
        else:
            files[rel] = known[rel] if rel in known else digest(path)
            if capture is not None:
                capture[rel] = stat_identity(st)
    return {"files": files, "directories": directories}


def _is_immutable_delivery_stage(layout, tool, run_id, path):
    parent = layout.path(f".runtime/refinement/delivery/{tool}/{run_id}")
    return path.parent == parent and bool(re.fullmatch(r"[0-9a-f]{64}", path.name))


def _stage_tree(source, destination, stamps, link_all_regular=False):
    """Share sealed payloads only. Reports and small control files can be rewritten in place."""
    destination.mkdir(mode=0o700)
    staged = {}
    directories = [(source, destination)]
    for rel, path, st in _entries(source):
        target = destination / rel
        if stat.S_ISDIR(st.st_mode):
            target.mkdir(mode=0o700)
            directories.append((path, target))
            continue
        if rel in stamps and stat_identity(st)[:4] != stamps[rel][:4]:
            raise PublicationError("publication staging changed during preparation")
        if rel in stamps and stat_identity(st) != stamps[rel]:
            # Two delivery paths can refer to the same source inode. Linking
            # the first changes ctime; don't inherit trust across that change.
            stamps.pop(rel)
        can_link = rel in stamps and (
            link_all_regular
            or (st.st_size >= FAST_VERIFY_MIN_BYTES and (destination.name == "delivery" or rel == "assembly.fa"))
        )
        if can_link:
            try:
                os.link(path, target, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
            else:
                # Only link-count/ctime may have changed. Include the new
                # ctime in subsequent in-process checks (even restored mtimes).
                linked = stat_identity(target.lstat())
                if linked[:4] != stamps[rel][:4]:
                    raise PublicationError("publication staging changed during preparation")
                staged[rel] = stamps[rel] = linked
                continue
        # A copy has a new inode: never give it the source's verification stamp.
        shutil.copy2(path, target, follow_symlinks=False)
    for src, dst in reversed(directories):
        shutil.copystat(src, dst, follow_symlinks=False)
    return staged


def _sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def sync_tree(directory):
    # Even hardlinked producers may have dirty pages. Keep the durability
    # barrier, but overlap independent flushes and flush each inode only once.
    directories, files = [directory], {}
    for _, path, st in _entries(directory):
        if stat.S_ISDIR(st.st_mode):
            directories.append(path)
        else:
            files.setdefault((st.st_dev, st.st_ino), path)
    if len(files) >= 32:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for _ in pool.map(_sync_file, files.values()):
                pass
    else:
        for path in files.values():
            _sync_file(path)
    sync_directories(*directories)


def matches(directory, expected, *, fast: bool = False, stamps=None, capture=None):
    try:
        if not fast or strict_verify():
            return inventory(directory, capture=capture) == expected
        if not isinstance(expected, dict) or not isinstance(expected.get("files"), dict):
            return False
        files = expected["files"]
        seen, directories = set(), []
        for rel, path, st in _entries(Path(directory)):
            if stat.S_ISDIR(st.st_mode):
                directories.append(rel)
                continue
            if rel not in files:
                return False
            seen.add(rel)
            # Transaction-local 5-tuple stamps include (dev, ino, size, mtime_ns, ctime_ns).
            # An exact match proves this verified inode was neither written,
            # replaced, nor utime-restored; any mismatch (including EXDEV copies)
            # escalates to exact byte verification.
            current_id = stat_identity(st)
            stamp = (stamps or {}).get(rel, ())
            if isinstance(stamp, tuple) and len(stamp) == 5:
                if stamp == current_id:
                    if capture is not None:
                        capture[rel] = current_id
                    continue
                stamp = ()
            if not verify_sealed_file(path, files[rel], stamp=stamp or (), min_bytes=FAST_VERIFY_MIN_BYTES,
                                      check_header=True, allow_symlink=False, hasher=digest):
                return False
            if capture is not None:
                capture[rel] = current_id
        return directories == expected.get("directories") and seen == files.keys()
    except (OSError, ValueError):
        return False


def _receipt_stamps(journal, area):
    stamps = dict(journal["areas"][area].get("large_file_stats", {}))
    if area == "final" and journal.get("fasta_stat"):
        stamps["assembly.fa"] = journal["fasta_stat"]
    return stamps


def targets(layout, tool):
    if tool not in TOOL_DIRECTORIES:
        raise PublicationError("unknown refinement publication tool")
    code = TOOL_DIRECTORIES[tool]
    return {"final": layout.path(f"05_final/{code}"),
            "report": layout.path(f"06_report/02_refinement/{code}"),
            "delivery": layout.path(f"07_delivery/{code}")}


def pointer_path(layout, tool):
    if tool not in TOOL_DIRECTORIES:
        raise PublicationError("unknown refinement publication tool")
    return layout.path(f".runtime/refinement/publication/{tool}.json")


def journal_path(layout, transaction):
    if not isinstance(transaction, str) or not re.fullmatch(r"[0-9a-f]{32}", transaction):
        raise PublicationError("invalid publication transaction")
    return layout.path(f".runtime/refinement/publications/{transaction}/journal.json")


def read_json(path):
    if path.is_symlink() or not path.is_file():
        raise PublicationError("publication metadata must be a regular file")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise PublicationError("invalid publication metadata")
    return value


def current_publication(root, tool, *, verify=True, _stamps=None):
    layout = WorkspaceLayout.detect(Path(root))
    pointer = pointer_path(layout, tool)
    if not pointer.exists():
        return None
    state = read_json(pointer)
    if state.get("schema") != SCHEMA or state.get("tool") != tool:
        raise PublicationError("invalid tool publication pointer")
    if state.get("status") == "none":
        return None
    if state.get("status") == "rolling_back":
        raise PublicationError("tool publication rollback is incomplete; recover before reading")
    if state.get("status") != "committed":
        raise PublicationError("tool publication is incomplete; recover it before treating any result as final")
    journal_file = journal_path(layout, state.get("transaction"))
    if digest(journal_file) != state.get("journal_sha256"):
        raise PublicationError("publication receipt changed")
    journal = read_json(journal_file)
    if (journal.get("schema") != SCHEMA or journal.get("schema_version") != 1 or journal.get("state") != "committed"
            or journal.get("tool") != tool or journal.get("transaction") != state["transaction"]
            or set(journal.get("areas", {})) != set(AREAS)):
        raise PublicationError("unsupported or incomplete publication receipt")
    if verify:
        fast = not strict_verify()
        for name, target in targets(layout, tool).items():
            stamps = _stamps[name] if _stamps is not None else _receipt_stamps(journal, name)
            if not matches(target, journal["areas"][name]["new"], fast=fast, stamps=stamps):
                raise PublicationError("published " + name + " changed or is incomplete")
    return journal


def committed_final_history(layout, tool):
    """Older App projects can still resolve their exact sources after staging is reclaimed."""
    yield from committed_area_history(layout, tool, "final")


def committed_area_history(layout, tool, name):
    if name not in AREAS:
        raise PublicationError("unknown publication area")
    current = current_publication(layout.root,tool,verify=False)
    seen = set()
    while current:
        txid = current["transaction"]
        if txid in seen:
            raise PublicationError("cycle in tool publication history")
        seen.add(txid)
        previous = current.get("previous_pointer")
        if not previous or previous.get("status") == "none":
            break
        if previous.get("status") != "committed" or previous.get("tool") != tool:
            raise PublicationError("invalid previous tool publication pointer")
        old = journal_path(layout,previous["transaction"])
        if digest(old) != previous["journal_sha256"]:
            raise PublicationError("previous tool publication journal changed")
        history = read_json(old)
        area = current["areas"][name]
        if (history.get("state") != "committed" or history.get("tool") != tool
                or history.get("transaction") != previous["transaction"] or history["areas"][name]["new"] != area["previous"]):
            raise PublicationError("previous tool publication does not match its successor")
        if not area.get("unchanged"):
            yield journal_path(layout,txid).parent / "previous" / name, area["previous"]["files"]
        current = history


def release_published_stages(layout, tool, result, record, receipt, delivery, batch):
    """Only remove an exact regular-file stage already present in the verified public generation."""
    code, run = TOOL_DIRECTORIES[tool], receipt["run_id"]
    live = targets(layout,tool)
    private = {"final":layout.path(f".runtime/refinement/{code}/{run}/final"),
               "delivery":layout.path(f".runtime/refinement/delivery/{tool}/{run}/{receipt['delivery_validation']['generation_sha256']}")}
    selected = {"final":Path(result["staging"]), "report":Path(record["report"]["directory"]), "delivery":delivery}
    base = layout.path(f"04_refinement/{code}/05_report/{run}")
    if selected["report"].parent == base and re.fullmatch(r"site-[a-f0-9]{20}",selected["report"].name):
        private["report"] = selected["report"]
    # Redirect live references before reclaiming. An interruption can only leave an extra copy.
    result["staging"] = record["final_staging"] = str(live["final"])
    record["report"].update(directory=str(live["report"]), report=str(live["report"] / "report.html"))
    durable_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"),batch)
    fast = not strict_verify()
    tx_stamps = _get_committed_stamps(receipt["transaction"]) if fast else None
    for area, path in private.items():
        if selected.get(area) != path or path == live[area] or not path.exists():
            continue
        expected = receipt["areas"][area]["new"]
        receipt_stamps = _receipt_stamps(receipt, area)
        live_stamps = tx_stamps[1][area] if tx_stamps else receipt_stamps
        live_capture = {} if (fast and not tx_stamps) else None
        if not matches(live[area], expected, fast=fast, stamps=live_stamps, capture=live_capture):
            continue
        path_stamps = tx_stamps[0][area] if tx_stamps else ({**receipt_stamps, **live_capture} if live_capture else receipt_stamps)
        if matches(path, expected, fast=fast, stamps=path_stamps):
            try:
                shutil.rmtree(path)
                sync_directories(path.parent)
            except OSError as exc:
                print(f"[PROJECT STAGING] publication is committed; could not remove {path}: {exc}",file=sys.stderr)


def validate_set(final, report, delivery, tool, run_id, validate_delivery, *, inventories=None):
    final_files = inventories["final"]["files"] if inventories else inventory(final)["files"]
    report_files = inventories["report"]["files"] if inventories else inventory(report)["files"]
    provenance = read_json(final / "provenance.json")
    if (provenance.get("schema") != "cgat.refinement-publication" or provenance.get("schema_version") != 1
            or provenance.get("tool") != tool or provenance.get("run_id") != run_id
            or provenance.get("execution", {}).get("status") != "success"):
        raise PublicationError("publication needs a successful tool-bound admitted result")
    if set(provenance.get("artifacts", {})) != {"assembly.fa", "final_path.json", "sources.tsv", "remaining_gaps.tsv"}:
        raise PublicationError("incomplete final result")
    for name, sha in provenance["artifacts"].items():
        if name not in final_files or final_files[name] != sha:
            raise PublicationError("final artifact changed before publication")
    path = read_json(final / "final_path.json")
    if (path.get("schema") != "cgat.refined-final-path" or path.get("schema_version") != 1 or path.get("tool") != tool
            or path.get("baseline") != provenance.get("baseline")
            or path.get("recipe_sha256") != provenance["execution"].get("recipe_sha256")):
        raise PublicationError("delivery Final Path is not the admitted refined path")
    manifest = read_json(report / "manifest.json")
    if (manifest.get("schema") != "cgat.refinement-report"
            or manifest.get("binding", {}).get("provenance_sha256") != final_files["provenance.json"]
            or manifest.get("files") != {name: sha for name, sha in report_files.items() if name != "manifest.json"}
            or not (report / "report.html").is_file()):
        raise PublicationError("portable report does not bind the admitted result")
    # The real App format validator must inspect both archives, sequence/source
    # availability and Final Path identities. Hashes supplied by a user are not
    # an alternative. Tests inject a fixture validator, never a production flag.
    proof = validate_delivery(delivery, final)
    expected = {row["chr"]: {"length": row["length"], "sha256": row["sha256"]} for row in path["chromosomes"]}
    if (not isinstance(proof, dict) or proof.get("schema") != "cgat.refinement-delivery-validation"
            or proof.get("schema_version") != 1 or proof.get("tool") != tool or proof.get("run_id") != run_id
            or proof.get("modes") != ["full", "light"] or not proof.get("validator")
            or proof.get("final_path_sha256") != provenance["artifacts"]["final_path.json"]
            or proof.get("assemblies") != expected
            or proof.get("provenance_sha256") != final_files["provenance.json"]
            or proof.get("report_manifest_sha256") != report_files["manifest.json"]):
        raise PublicationError("App delivery validator did not prove both packages represent this refined result")
    return proof


def _save(layout, journal):
    durable_json(journal_path(layout, journal["transaction"]), journal)


def _commit_pointer(layout, journal):
    durable_json(pointer_path(layout, journal["tool"]), {"schema": SCHEMA, "tool": journal["tool"], "status": "committed",
                 "transaction": journal["transaction"], "journal_sha256": digest(journal_path(layout, journal["transaction"]))})


def _rollback(layout, journal):
    private = journal_path(layout, journal["transaction"]).parent
    for area, target in reversed(list(targets(layout, journal["tool"]).items())):
        row = journal["areas"][area]
        prepared, backup = private / "prepared" / area, private / "previous" / area
        if row.get("unchanged") is True:
            if (row["new"] != row["previous"] or not matches(target, row["new"])
                    or prepared.exists() or backup.exists()):
                raise PublicationError("unchanged publication area changed; refusing rollback: " + area)
            continue
        if target.exists():
            if matches(target, row["new"]) and not prepared.exists():
                rename_synced(target, prepared)
            elif not matches(target, row["previous"]):
                raise PublicationError("publication target changed; refusing destructive rollback: " + area)
        if backup.exists():
            if target.exists() or not matches(backup, row["previous"]):
                raise PublicationError("publication backup changed; refusing overwrite: " + area)
            rename_synced(backup, target)
        restored = not target.exists() if row["previous"] is None else matches(target, row["previous"])
        if not restored:
            raise PublicationError("could not restore previous publication: " + area)
    journal["state"] = "rolled_back"
    _forget_committed_stamps(journal["transaction"])
    _save(layout, journal)
    durable_json(pointer_path(layout, journal["tool"]), journal["previous_pointer"] or
                 {"schema": SCHEMA, "tool": journal["tool"], "status": "none"})


def recover_publication(root, lock, tool, validate_delivery):
    layout = layout_and_lock(root, lock)
    state = read_json(pointer_path(layout, tool))
    if state.get("schema") != SCHEMA or state.get("tool") != tool:
        raise PublicationError("no interrupted publication to recover")
    if state.get("status") in ("none", "committed"):
        # Retrying recovery after the final pointer write is harmless.
        current = current_publication(root, tool)
        return {"status": state["status"], "transaction": current["transaction"] if current else None}
    if state.get("status") not in ("publishing", "rolling_back"):
        raise PublicationError("no interrupted publication to recover")
    journal = read_json(journal_path(layout, state.get("transaction")))
    if (journal.get("schema") != SCHEMA or journal.get("schema_version") != 1 or journal.get("tool") != tool
            or journal.get("transaction") != state["transaction"] or set(journal.get("areas", {})) != set(AREAS)):
        raise PublicationError("invalid interrupted publication journal")
    if state["status"] == "rolling_back":
        if journal.get("state") not in ("committed", "rolled_back"):
            raise PublicationError("invalid batch rollback journal")
        _rollback(layout, journal)
        return {"status": "rolled_back", "transaction": journal["transaction"]}
    if journal.get("state") == "committed":
        current = targets(layout, tool)
        if not all(matches(current[area], journal["areas"][area]["new"]) for area in AREAS):
            raise PublicationError("completed publication changed before receipt recovery")
        validate_set(current["final"], current["report"], current["delivery"], tool, journal["run_id"], validate_delivery)
        if "input_seal" in journal:
            from refinement_batch import check_aliases, check_seal
            try:
                seal = journal["input_seal"]
                check_aliases(seal["aliases"])
                check_seal(seal["baseline"])
                check_seal(seal["reads"])
            except (OSError, ValueError, KeyError):
                journal["state"] = "rolling_back"
                _save(layout, journal)
                _rollback(layout, journal)
                raise
        _commit_pointer(layout, journal)
        return {"status": "committed", "transaction": journal["transaction"]}
    if journal.get("state") not in {"publishing", "rolling_back", "rolled_back"}:
        raise PublicationError("unsupported publication recovery state")
    _rollback(layout, journal)
    return {"status": "rolled_back", "transaction": journal["transaction"]}


def undo_batch_publication(root, lock, receipt):
    """Reverse only this batch's still-current transaction, never an older publication."""
    layout = layout_and_lock(root, lock)
    tool = receipt['tool']
    current = current_publication(root, tool)
    if not current or current['transaction'] != receipt['transaction']:
        raise PublicationError('publication changed before batch rollback')
    # Fence readers and recovery *before* touching any hash-bound journal or area.
    durable_json(pointer_path(layout, tool), dict(schema=SCHEMA, tool=tool, status='rolling_back',
                                                 transaction=current['transaction']))
    _rollback(layout, current)


def publish_result(root, lock, result, report, delivery, validate_delivery, *, validate_seal=None, recovery_seal=None):
    layout = layout_and_lock(root, lock)
    root, tool, run_id = layout.root, result["tool"], result["run_id"]
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise PublicationError("invalid publication run")
    current = targets(layout, tool)
    previous = current_publication(root, tool)
    pointer = pointer_path(layout, tool)
    prior_pointer = read_json(pointer) if pointer.exists() else None
    for target in current.values():
        if (target.exists() or target.is_symlink()) and previous is None:
            raise PublicationError("refusing to replace an unowned final/report/delivery directory")
    source = {"final": Path(result["staging"]), "report": Path(report["directory"]), "delivery": Path(delivery)}
    transaction = uuid.uuid4().hex
    private = journal_path(layout, transaction).parent
    fast = not strict_verify()
    inventories = {}
    source_stamps = {area: {} for area in AREAS}
    installed = {area: {} for area in AREAS}
    for area, path in source.items():
        if not path.is_absolute() or not path.resolve().is_relative_to(root):
            raise PublicationError("publication staging must belong to its workspace")
        if path == root or private.is_relative_to(path) or any(path in target.parents for target in current.values()):
            raise PublicationError("publication staging cannot contain public or transaction namespaces")
        layout.path(path.relative_to(root).as_posix())
        # The stable-byte digest memo is normally warm from report/delivery
        # validation. Never manufacture a trusted stamp from an unverified file.
        inventories[area] = inventory(path, capture=source_stamps[area])
    marker = read_json(layout.path(f"04_refinement/{TOOL_DIRECTORIES[tool]}/02_jobs/{run_id}/invocation.json"))
    if (marker.get("status") not in {"staged", "published"} or marker.get("tool") != tool or marker.get("run_id") != run_id
            or marker.get("provenance_sha256") != inventories["final"]["files"].get("provenance.json")):
        raise PublicationError("native attempt completion marker does not bind this publication")
    if inventories["report"]["files"].get("manifest.json") != report.get("manifest_sha256"):
        raise PublicationError("prepared report manifest changed")
    proof = validate_set(source["final"], source["report"], source["delivery"], tool, run_id, validate_delivery, inventories=inventories)
    ensure_directory(private / "prepared")
    ensure_directory(private / "previous")
    journal = {"schema": SCHEMA, "schema_version": 1, "transaction": transaction, "tool": tool, "run_id": run_id,
               "server_final_directory": str(layout.path("05_final")),
               "state": "preparing", "previous_pointer": prior_pointer, "delivery_validation": proof, "areas": {}}
    if recovery_seal is not None:
        journal["input_seal"] = recovery_seal
    for area in AREAS:
        expected = inventories[area]
        old = previous["areas"][area]["new"] if previous else None
        unchanged = expected == old
        if unchanged:
            prepared = current[area]
            stamps = _receipt_stamps(previous, area)
        else:
            prepared = private / "prepared" / area
            link_all = area == "delivery" and _is_immutable_delivery_stage(layout, tool, run_id, source[area])
            stamps = (_stage_tree(source[area], prepared, source_stamps[area], True) if link_all
                      else _stage_tree(source[area], prepared, source_stamps[area]))
        if not matches(prepared, expected, fast=fast, stamps=stamps, capture=installed[area]):
            raise PublicationError("publication staging changed during preparation")
        if not unchanged:
            if not matches(source[area], expected, fast=fast, stamps=source_stamps[area]):
                raise PublicationError("publication staging changed during preparation")
            sync_tree(prepared)
        if area == "final":
            st = (prepared / "assembly.fa").stat()
            journal["fasta_stat"] = [st.st_size, st.st_mtime_ns]
        row = journal["areas"][area] = {"new": expected, "previous": old, "unchanged": unchanged}
        extra = {rel: list(stamp[2:4]) for rel, stamp in installed[area].items()
                 if stamp[2] >= FAST_VERIFY_MIN_BYTES and (area != "final" or rel != "assembly.fa")}
        if extra:
            row["large_file_stats"] = extra
        ensure_directory(current[area].parent)
    layout_and_lock(root, lock)
    journal["state"] = "publishing"
    _save(layout, journal)
    durable_json(pointer, {"schema": SCHEMA, "tool": tool, "status": "publishing", "transaction": transaction})
    try:
        for area in AREAS:
            if journal["areas"][area].get("unchanged") is True:
                if not matches(current[area], journal["areas"][area]["new"], fast=fast, stamps=installed[area]):
                    raise PublicationError("unchanged publication area changed before commit")
                continue
            if current[area].exists():
                if not matches(current[area], journal["areas"][area]["previous"], fast=fast, stamps=_receipt_stamps(previous, area)):
                    raise PublicationError("previous publication changed before replacement")
                rename_synced(current[area], private / "previous" / area)
            rename_synced(private / "prepared" / area, current[area])
        layout_and_lock(root, lock)
        if not all(matches(current[area], inventories[area], fast=fast, stamps=installed[area]) for area in AREAS):
            raise PublicationError("new publication changed before commit")
        if not fast:
            validate_set(current["final"], current["report"], current["delivery"], tool, run_id, validate_delivery)
        if validate_seal is not None:
            validate_seal()
        journal["state"] = "committed"
        _save(layout, journal)
        if validate_seal is not None:
            try:
                validate_seal()
            except Exception:
                journal["state"] = "rolling_back"
                raise
        _commit_pointer(layout, journal)
    except Exception:
        if journal["state"] != "committed":
            journal["state"] = "rolling_back"
            _save(layout, journal)
            _rollback(layout, journal)
        raise
    if fast:
        _remember_committed_stamps(transaction, source_stamps, installed)
    return current_publication(root, tool, _stamps=installed if fast else None)
