"""One journal for details, catalog links, report, bundle and completion. Pointer last."""

import re
from refinement_commit import layout_and_lock, inventory, matches as dir_matches, sync_tree, read_json
from run_orchestration import sha256_file
from runtime_verification import file_stat_stamp, output_header, strict_verify, verify_sealed_file
from workspace_migration import durable_json, rename_synced, ensure_directory, sync_directories

HOME = ".runtime/telomere"
_HEX64_RE = re.compile(r"^[a-f0-9]{64}$")


def _capture_stamps(path):
    if path.is_symlink():
        return None
    if path.is_dir():
        return {
            p.relative_to(path).as_posix(): file_stat_stamp(p)
            for p in sorted(path.rglob("*"))
            if p.is_file() and not p.is_symlink()
        }
    if path.is_file():
        return file_stat_stamp(path)
    return None


def _entry_matches(path, expected, *, stamps=None, fast=False):
    if not fast or strict_verify():
        return identity(path) == expected
    if expected is None:
        return not path.exists() and not path.is_symlink()
    if path.is_symlink():
        raise ValueError("linked publication entry: " + str(path))
    if isinstance(expected, dict):
        return dir_matches(path, expected, fast=True, stamps=stamps if isinstance(stamps, dict) else None)
    if isinstance(expected, str):
        return path.is_file() and verify_sealed_file(
            path,
            expected,
            stamp=stamps if isinstance(stamps, list) else None,
            strict=False,
            check_header=True,
            allow_symlink=False,
            hasher=sha256_file,
        )
    return False


def identity(path, *, precomputed=None):
    if path.is_symlink():
        raise ValueError("linked publication entry: " + str(path))
    if path.is_dir():
        if isinstance(precomputed, dict) and precomputed and not strict_verify():
            validated = {}
            for rel, sha in precomputed.items():
                if not isinstance(rel, str) or not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
                    continue
                target = path / rel
                if not target.is_symlink() and target.is_file() and target.stat().st_size > 0:
                    output_header(target)
                    validated[rel] = sha
            return inventory(path, precomputed=validated)
        return inventory(path)
    if path.is_file():
        if isinstance(precomputed, str) and _HEX64_RE.fullmatch(precomputed) and not strict_verify():
            if path.stat().st_size > 0:
                output_header(path)
                return precomputed
        return sha256_file(path)
    if path.exists():
        raise ValueError("nonregular publication entry")
    return None


def recover(layout, lock):
    layout_and_lock(layout.root, lock)
    pending = layout.path(HOME + "/publishing.json")
    if not pending.exists() and not pending.is_symlink():
        return
    pointer = read_json(pending)
    tx = pointer["transaction"]
    if not re.fullmatch("[a-f0-9]{32}", tx):
        raise ValueError("invalid transaction id")
    directory = layout.path(f"{HOME}/transactions/{tx}")
    journal = directory / "journal.json"
    if sha256_file(journal) != pointer["sha256"]:
        raise ValueError("changed publication journal")
    entries = read_json(journal)["entries"]
    committed = directory / "committed.json"
    if committed.exists():
        if read_json(committed) != pointer or any(
            identity(layout.path(e["path"])) != e["next"] for e in entries
        ):
            raise ValueError("invalid committed transaction")
    else:
        for i, e in reversed(list(enumerate(entries))):
            path = layout.path(e["path"])
            old = directory / f"old-{i}"
            new = directory / f"new-{i}"
            actual = identity(path)
            backup = identity(old)
            if actual == e["next"] and not new.exists():
                rename_synced(path, new)
                actual = None
            if backup is not None:
                if actual is not None or backup != e["previous"]:
                    raise ValueError("refusing to roll back modified entry")
                rename_synced(old, path)
            elif actual != e["previous"]:
                raise ValueError("unowned or missing prior publication")
    pending.unlink()
    sync_directories(pending.parent)


class Transaction:
    def __init__(self, layout, lock, batch):
        if not re.fullmatch("[a-f0-9]{32}", batch):
            raise ValueError("invalid batch id")
        recover(layout, lock)
        self.layout = layout
        self.lock = lock
        self.batch = batch
        self.home = layout.path(f"{HOME}/transactions/{batch}")
        self.home.mkdir(parents=True, exist_ok=False)
        self.entries = []
        self._stage_stamps = []

    def add(self, relative, staging, expected=None, *, known_hashes=None):
        target = self.layout.path(relative)
        ensure_directory(target.parent)
        fast = not strict_verify()
        if not _entry_matches(target, expected, fast=fast) or any(e["path"] == relative for e in self.entries):
            raise ValueError("unowned or duplicate publication target: " + relative)
        nxt = identity(staging, precomputed=known_hashes)
        if nxt is None:
            raise ValueError("missing staged publication")
        stamps = _capture_stamps(staging)
        rename_synced(staging, self.home / f"new-{len(self.entries)}")
        self.entries.append(dict(path=relative, previous=expected, next=nxt))
        self._stage_stamps.append(stamps)

    def commit(self, check=lambda: None):
        layout_and_lock(self.layout.root, self.lock)
        check()
        journal = self.home / "journal.json"
        durable_json(journal, dict(schema="cgat.telomere-transaction.v1", entries=self.entries))
        sync_tree(self.home)
        pointer = dict(transaction=self.batch, sha256=sha256_file(journal))
        pending = self.layout.path(HOME + "/publishing.json")
        durable_json(pending, pointer)
        fast = not strict_verify()
        try:
            for i, e in enumerate(self.entries):
                target = self.layout.path(e["path"])
                stage = self.home / f"new-{i}"
                stamps = self._stage_stamps[i] if i < len(self._stage_stamps) else None
                if not _entry_matches(target, e["previous"], fast=fast) or not _entry_matches(
                    stage, e["next"], stamps=stamps, fast=fast
                ):
                    raise ValueError("staged or previous publication changed")
                if target.exists():
                    rename_synced(target, self.home / f"old-{i}")
                rename_synced(stage, target)
            layout_and_lock(self.layout.root, self.lock)
            check()
            if any(
                not _entry_matches(
                    self.layout.path(e["path"]),
                    e["next"],
                    stamps=(self._stage_stamps[i] if i < len(self._stage_stamps) else None),
                    fast=fast,
                )
                for i, e in enumerate(self.entries)
            ):
                raise ValueError("publication changed during commit")
            durable_json(self.home / "committed.json", pointer)
        except BaseException:
            recover(self.layout, self.lock)
            raise
        pending.unlink()
        sync_directories(pending.parent)
