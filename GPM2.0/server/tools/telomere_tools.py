"""Explicit installer and read-only runtime verifier for terminal refiners."""

from copy import deepcopy
from functools import lru_cache
import json
import os

try:
    from runtime_verification import strict_audit, strict_verify
except ModuleNotFoundError:
    from .runtime_verification import strict_audit, strict_verify
import shutil
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
import refinement_tools as _refinement_tools
from refinement_tools import (
    ToolError,
    current_platform,
    digest,
    fingerprint,
    load_lock as gap_lock,
    package_receipt,
    safe_path,
    validate_runtime,
)


def _fallback_strip_source_backed_pyc(record):
    if not isinstance(record, dict) or not isinstance(record.get("files_sha256"), dict):
        return record
    files = record["files_sha256"]
    members = set(files)
    cleaned = {}
    for relative, sha in files.items():
        path = PurePosixPath(relative)
        parts = path.name.split(".")
        if (
            path.parent.name == "__pycache__"
            and path.suffix == ".pyc"
            and len(parts) >= 3
            and parts[0]
            and parts[-1] == "pyc"
            and (path.parent.parent / f"{parts[0]}.py").as_posix() in members
        ):
            continue
        cleaned[relative] = sha
    return record if len(cleaned) == len(files) else {**record, "files_sha256": cleaned}


strip_source_backed_pyc = getattr(_refinement_tools, "strip_source_backed_pyc", _fallback_strip_source_backed_pyc)
from telomere_config import TOOLS, canonical_tool
from workspace_migration import durable_json, rename_synced
from refinement_commit import inventory, sync_tree

LOCK = Path(__file__).resolve().parents[1] / "contracts/telomere-tools.lock.json"
PLATFORMS = {"linux-64", "linux-aarch64"}


def load_lock():
    lock = json.loads(LOCK.read_text())
    if (
        lock["schema"] != "cgat.telomere-tool-lock"
        or lock["schema_version"] != 1
        or set(lock["tools"]) != set(TOOLS)
        or set(lock["platforms"]) != PLATFORMS
        or any(set(w["packages"]) != PLATFORMS for w in lock["wheels"].values())
    ):
        raise ToolError("unsupported telomere lock")
    return lock


# Only these exact tool definitions keep identical non-bundled teloclip/quartet
# installs (differing solely by removed Python adapter pins or bundled degap bumps).
# Keep their original versioned install directory (also for subsequent upgrades).
_LEGACY_LOCK = "241565640fb4353c4ad362356845242f36d218bba340d27572119c6c6aa673c5"
_PREV_ADAPTER_FREE_LOCKS = (
    "bc66a649221608435974c4246cc6d2fb514d4d3954b7be5d8a509072c45a5566",
    "64b70c40775067a74321f33f2f235f1a74e7d76a885aae79062035074a692060",
    "12218555ee053d20d3bf7eacb2af43e6257be0dbe20731e20d7ee3f42e06f8a3",
    "413bc80401f8a9e0c32704d67b949a2dab283c9a49ee445fa27ac09d5c5454be",
    "7f3105ed01e88d294a888b3fcc6d0ab27b0fc6ece4f5e822b7e6f09dd1c6f0f1",
    "bfa7c87c3c7b7ee4f02d820383f0b03e1b4f5b33adec94c3a7f921dd07d9ab22",
    "524e0b99b1ac2ead6acdda9f0285c5daa004f5659367fcba491eb057f7668124",
    "1a83fc82d89b3c1ec032a68fac85c8748e896022c1df2ae23523ca360cb9c3cf",
    "5dfa17bfa5d7694b5f9690c3203e58c0ac0c5bc21c2678d062ab5b70eba060cc",
    "71457534926e778c3f2ae62a4f9fcf4c42224cc24cb7c77e5c9b6729ce0707d3",
    "9d3e049566e466ce0a5f4ea5a11f2dfedcad199dc97185b6c33473e31d9882c3",
    "0624b8d9d872156ed8e891169c2c9ae13ce4a1b237004d3b44067ec6b31c2374",
    "d70e3107204b50e13e9a923133b82003e1cbcf4f807e0a02ebd90a1fcd80e94b",
    "6abb6bb754bed597f0e1c85ee5c1961e0a1396352f3ae6727507494288ab60ea",
    "26404f8930bde0221bed4522e17d73b5ca9a5813986d59bebc64acfbc2bc611a",
    "6cfc2a73b20c9b05bf0440582385541320e43339144de812d6da3dbcd7c4f881",
    "97f49fd17fa4890ed0db24acdcc77321511bae35a680918132fc2bc4a8240992",
    "ec5fc42699d978bcc2a0f6a7d38831fad9ed67cee886404977b38f9ba2ec7b31",
    "74d320dcaf49da71fff165a4de46cd20521983853ce505ccc415d216db266997",
    "51c65be68d3bb3544e52564ddaa9a50fdcf819d56ca0c8efb4fc7c4e9b8d4e52",
    "7bcd9a7e0ad83089d60f131c749904313333ca814c22405eba25a70aecc3eb43",
    "4fc80d8133478812c1a5ba4c71f729ddffc9e18cda947e562e9268ce4f9d8dee",
    "b36c15a7a63ee3564e73a203de501d4354d12a8b4db5d3f091b0f9f5eb12388e",
    "35b1afee326e7926f6a3403354aad657933cef9176b1a15521e429222f84e956",
    "6f5ef190391661178caa0a4d8d18af39f9472b21490538a9fae4b06dc8ab0d52",
    "a132b725cb16e4b6596e589d928a5bd7d292d463ab59acd8b65b1be7c49887b2",
    "48c72252a2af9dcfb2cf727e8134c1b5594359ff3b1961715efdda1396ad90fa",
    "f1d148aa3656d8281b4713549a6f0400de70fd85712362f4db9473b681ea1741",
)
_ADAPTER_FREE_LOCK = "fa3eeaca9c7f48284d51400e41cbaebf59922decc96611ca175321c004ef87d6"
_LEGACY_LOCKS = (_LEGACY_LOCK, *_PREV_ADAPTER_FREE_LOCKS)


def _runtime_home(prefix, tool, tag):
    directory = _LEGACY_LOCK if tag in (*_PREV_ADAPTER_FREE_LOCKS, _ADAPTER_FREE_LOCK) else tag
    return safe_path(prefix, f"share/cgat/telomere/{tool}/{directory}")


# These projections of the last whole-lock installation preserve both its
# physical directory and its existing native recipe fingerprint. Future source
# or wheel changes get a distinct directory without adding whole-lock aliases.
_EXTERNAL_V1 = {
    "teloclip": "f16e4c5e847b3d1e401ee80dff7b169a1dcd9446f044f4d01743c2e1e5996e71",
    "telocomp": "d28ab8efdfd1c75084d4c8f6eccdbe365241fbbead72e54873ba34c841b02db1",
}


def _external_tag(tool, lock):
    definition = lock["tools"][tool]
    scope = fingerprint({"tool": definition, "wheels": {
        name: lock["wheels"][name] for name in definition["wheel_dependencies"]
    }})
    return _ADAPTER_FREE_LOCK if scope == _EXTERNAL_V1[tool] else scope


def runtime_path(prefix, tool, lock):
    tag = fingerprint(lock) if tool == "degap" else _external_tag(tool, lock)
    return _runtime_home(prefix, tool, tag)


def _installed_tag(saved):
    tag = saved.get("tool_lock_sha256", saved.get("lock_sha256"))
    if not isinstance(tag, str) or not re.fullmatch("[0-9a-f]{64}", tag):
        raise ToolError("invalid installed telomere lock identity")
    return _ADAPTER_FREE_LOCK if tag in _LEGACY_LOCKS else tag


def _external_identity(saved, tag):
    # Audit receipts retain their full lock. Native recipes consume only the
    # verified tool's provenance, independent of changes to unrelated tools.
    result = dict(saved, lock_sha256=tag)
    result.pop("adapter_files", None)
    result.pop("tool_lock_sha256", None)
    return result


def artifact(pin, temp):
    cache = os.environ.get("CGAT_TELOMERE_ARCHIVES")
    if cache:
        path = Path(cache) / pin["sha256"]
    else:
        if not pin["url"].startswith("https://"):
            raise ToolError("unlocked download protocol")
        path = temp / pin["sha256"]
        with urllib.request.urlopen(pin["url"], timeout=90) as source, path.open("xb") as target:
            shutil.copyfileobj(source, target)
    if path.is_symlink() or digest(path) != pin["sha256"]:
        raise ToolError("telomere archive checksum mismatch")
    return path


def unpack(defn, lock, arch, stage, tmp):
    def copy(rel, src):
        path = safe_path(stage, rel)
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open("xb") as dst:
            shutil.copyfileobj(src, dst)

    pin = defn["source"]
    included = set()
    with tarfile.open(artifact(pin, tmp)) as archive:
        roots = set()
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if not parts or ".." in parts or parts[0] == "/":
                raise ToolError("unsafe source member")
            roots.add(parts[0])
            name = "/".join(parts[1:])
            match = next((p for p in pin["include"] if name == p or name.startswith(p + "/")), None)
            if match and not member.isdir():
                if not member.isfile():
                    raise ToolError("linked source member")
                with archive.extractfile(member) as src:
                    copy("source/" + name, src)
                included.add(match)
    if len(roots) != 1 or included != set(pin["include"]):
        raise ToolError("incomplete source archive")
    if digest(stage / "source/LICENSE") != defn["license"]["sha256"]:
        raise ToolError("license changed")
    if defn["distribution"] == "source" and "src/teloclip" in included:
        with (stage / "source/src/teloclip/_version.py").open("x") as f:
            f.write("__version__ = " + repr(defn["version"]) + "\n")
    for dep in defn["wheel_dependencies"]:
        pin = lock["wheels"][dep]["packages"][arch]
        with zipfile.ZipFile(artifact(pin, tmp)) as archive:
            for m in archive.infolist():
                if m.is_dir():
                    continue
                if stat.S_ISLNK(m.external_attr >> 16) or ".data/" in m.filename:
                    raise ToolError("unsupported wheel member")
                with archive.open(m) as src:
                    copy("overlay/" + m.filename, src)


def python_command(home, tool, code, *args):
    paths = [str(home / "overlay"), str(home / ("source/src" if tool == "teloclip" else "source/bin"))]
    return [
        sys.executable,
        "-IB",
        "-c",
        "import sys; sys.path[:0]=" + repr(paths) + "; " + code,
        *map(str, args),
    ]


def _normalize_telomere_receipt(record):
    if not isinstance(record, dict) or not isinstance(record.get("managed"), dict):
        return record
    managed = record["managed"]
    if isinstance(managed.get("tools"), dict) and isinstance(managed.get("dependencies"), dict):
        normalized = {
            **managed,
            "tools": {k: strip_source_backed_pyc(v) for k, v in managed["tools"].items()},
            "dependencies": {k: strip_source_backed_pyc(v) for k, v in managed["dependencies"].items()},
        }
    else:
        normalized = {k: strip_source_backed_pyc(v) for k, v in managed.items()}
    return {**record, "managed": normalized}


def _stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@lru_cache(maxsize=2)
def _default_lock(stamp):
    # Private to resolve; load_lock() still returns a fresh editable lock to callers.
    lock = load_lock()
    return lock, fingerprint(lock)


def _effective_receipt(old, tag, expected_revision=None):
    if (old is not None and old.get("lock_sha256") in _LEGACY_LOCKS and tag == _ADAPTER_FREE_LOCK
            and (expected_revision is None or old.get("revision") == expected_revision)):
        saved = dict(old, lock_sha256=tag)
        saved.pop("adapter_files", None)
        return saved
    return old


def _flat_tables(node):
    # JSON string-to-string inventories can be cloned with dict.copy instead
    # of deepcopy dispatching on every path and digest. Discover them once.
    if isinstance(node, dict):
        if all(isinstance(v, str) for v in node.values()):
            yield node
            return
        for value in node.values():
            yield from _flat_tables(value)
    elif isinstance(node, list):
        for value in node:
            yield from _flat_tables(value)


@lru_cache(maxsize=8)
def _fast_receipt(path, stamp, tag, expected_revision):
    saved = _normalize_telomere_receipt(_effective_receipt(json.loads(path.read_bytes()), tag, expected_revision))
    managed_sha = fingerprint(saved.get("managed")) if saved.get("tool") == "degap" else None
    return saved, tuple(_flat_tables(saved)), managed_sha


def _live_degap(prefix, lock, tag, saved, managed_sha):
    definition = lock["tools"]["degap"]
    prior = saved["managed"]
    old_source = (prior.get("tools") or {}).get("degap")
    if not isinstance(old_source, dict):
        raise ToolError("incompatible telomere runtime receipt")
    if saved["lock_sha256"] != tag:
        # Old telomere receipts embed the original gap receipt. Prove that no
        # recipe fields changed while the bundled source was updated in place.
        old_lock = deepcopy(lock)
        old_lock["tools"]["degap"]["revision"] = saved["revision"]
        old_lock["tools"]["degap"]["source"]["sha256"] = old_source.get("manifest_sha256")
        if (old_source.get("revision") != saved["revision"] or fingerprint(old_lock) != saved["lock_sha256"]):
            raise ToolError("telomere lock changed; run install.sh --telomere-tools degap")
    elif saved["revision"] != definition["revision"]:
        raise ToolError("incompatible telomere runtime receipt")
    managed = validate_runtime(prefix, tool="degap")
    source = managed["tools"]["degap"]
    if (source["revision"] != definition["revision"]
            or source["manifest_sha256"] != definition["source"]["sha256"]):
        raise ToolError("TelSeeker bundled source differs from telomere pin")
    if saved["lock_sha256"] == tag and prior.get("lock_sha256") == managed.get("lock_sha256"):
        if (prior["tools"]["degap"] != source
                or getattr(managed, "inventory_digest", managed_sha) != managed_sha):
            raise ToolError("incompatible TelSeeker source receipt")
        return saved
    # Keep the full dependency inventory, never hash a compact RuntimeIdentity
    # as JSON. Check that its selected digest is the one validated above.
    current = dict(prior, tools={"degap": source}, lock_sha256=managed["lock_sha256"])
    if fingerprint(current) != fingerprint(managed):
        raise ToolError("incompatible TelSeeker managed dependencies")
    result = dict(saved, revision=source["revision"], lock_sha256=tag, managed=current)
    result.pop("adapter_files", None)
    return result


def resolve(tool, *, install=False, prefix=None, lock=None):
    tool = canonical_tool(tool)
    if tool not in TOOLS:
        raise ToolError("unknown telomere tool")
    lock, tag = _default_lock(_stamp(LOCK)) if lock is None else (lock, fingerprint(lock))
    prefix = Path(prefix or sys.prefix).resolve()
    arch = current_platform()
    if not (prefix / "conda-meta").is_dir():
        raise ToolError("activate managed cgat-server environment")
    definition = lock["tools"][tool]
    scope = _external_tag(tool, lock) if tool != "degap" else None
    home = _runtime_home(prefix, tool, scope) if scope else None
    receipt = safe_path(prefix, "conda-meta/cgat-telomere-" + tool + ".json")
    if not install and (not receipt.is_file() or receipt.is_symlink()):
        raise ToolError(f"missing or linked {tool} runtime receipt; run install.sh --telomere-tools {tool}")
    minimap = shutil.which("minimap2")
    if minimap is None or Path(minimap).resolve() != (prefix / "bin/minimap2").resolve():
        raise ToolError("telomere refinement requires managed minimap2")
    if receipt.is_symlink():
        raise ToolError("linked telomere receipt")
    if not install and not strict_verify():
        saved, tables, managed_sha = _fast_receipt(receipt, _stamp(receipt), tag, definition["revision"])
        if (saved.get("schema") != "cgat.telomere-runtime.v1" or saved.get("platform") != arch
                or saved.get("tool") != tool or not isinstance(saved.get("managed"), dict)):
            raise ToolError("incompatible telomere runtime receipt")
        if tool == "degap":
            saved = _live_degap(prefix, lock, tag, saved, managed_sha)
        else:
            if _installed_tag(saved) != scope or saved.get("revision") != definition["revision"]:
                raise ToolError("telomere lock changed; run install.sh --telomere-tools " + tool)
            scripts = (["src/teloclip/cli.py"] if tool == "teloclip" else definition["entrypoints"])
            samtools = shutil.which("samtools")
            if (not samtools or Path(samtools).resolve() != (prefix / "bin/samtools").resolve()
                    or any(not safe_path(home / "source", rel).is_file() for rel in scripts)):
                raise ToolError("missing telomere entrypoint or samtools")
            if set(saved["managed"]) != set(definition["managed_dependencies"]):
                raise ToolError("incompatible telomere managed dependencies")
            if inventory(home) != saved["files"]:
                raise ToolError("changed telomere runtime files")
            _refinement_tools.check_managed_binaries(prefix, saved["managed"], gap_lock()["dependencies"], arch)
            saved = _external_identity(saved, scope)
        # Never expose the cached object: callers still receive independent JSON.
        return deepcopy(saved, {id(table): table.copy() for table in tables})
    old = json.loads(receipt.read_bytes()) if receipt.exists() else None
    saved = _effective_receipt(old, tag, definition["revision"])
    migrate = saved is not old
    upgrade = saved is not None and saved.get("lock_sha256") != tag
    reuse_home = upgrade and scope and _installed_tag(saved) == scope
    if upgrade:
        if not install:
            raise ToolError("telomere lock changed; run install.sh --telomere-tools " + tool)
        old_tag = old.get("lock_sha256", "")
        if (
            not re.fullmatch("[0-9a-f]{64}", old_tag)
            or old.get("tool") != tool
            or old.get("platform") != arch
            or old.get("schema") != "cgat.telomere-runtime.v1"
        ):
            raise ToolError("refusing to replace unknown telomere receipt")
        if (
            tool != "degap"
            and inventory(_runtime_home(prefix, tool, _installed_tag(old))) != old["files"]
        ):
            raise ToolError("prior runtime changed; refusing to replace its receipt")
    if tool == "degap":
        with strict_audit():  # issue/compare detailed installer provenance, never on fast resolve
            managed = validate_runtime(prefix, tool="degap")
        source = managed["tools"]["degap"]
        if (
            source["revision"] != definition["revision"]
            or source["manifest_sha256"] != definition["source"]["sha256"]
        ):
            raise ToolError("TelSeeker bundled source differs from telomere pin")
        files = {}
    else:
        deps = gap_lock()["dependencies"]
        managed = {d: package_receipt(prefix, d, deps[d], arch) for d in definition["managed_dependencies"]}
        for name in ("samtools", "minimap2"):
            if (
                not shutil.which(name)
                or Path(shutil.which(name)).resolve() != (prefix / "bin" / name).resolve()
            ):
                raise ToolError("unmanaged " + name)
        if install and (old is None or (upgrade and not reuse_home)):
            if home.exists() or home.is_symlink():
                raise ToolError("unowned telomere installation")
            home.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=home.parent) as tmp:
                tmp = Path(tmp)
                stage = tmp / "stage"
                stage.mkdir()
                unpack(definition, lock, arch, stage, tmp)
                code = (
                    "from teloclip.cli import main; main()"
                    if tool == "teloclip"
                    else "import telocomp_Filter_1,telocomp_Det_Ext,telocomp_maxmin,telocomp_Complement"
                )
                subprocess.run(
                    python_command(stage, tool, code, *(["extend", "--help"] if tool == "teloclip" else [])),
                    check=True,
                    env={**os.environ, "MPLCONFIGDIR": str(tmp / "mpl")},
                    stdout=subprocess.DEVNULL,
                )
                sync_tree(stage)
                rename_synced(stage, home)
        files = inventory(home)
    actual = dict(
        schema="cgat.telomere-runtime.v1",
        tool=tool,
        platform=arch,
        revision=definition["revision"],
        lock_sha256=fingerprint(lock),
        managed=managed,
        files=files,
    )
    if scope and scope != actual["lock_sha256"]:
        actual["tool_lock_sha256"] = scope
    if reuse_home and _normalize_telomere_receipt(_external_identity(saved, scope)) != _external_identity(actual, scope):
        raise ToolError("changed telomere installation; refusing to replace receipt")
    if receipt.is_symlink():
        raise ToolError("linked telomere receipt")
    if old is not None and not upgrade and _normalize_telomere_receipt(saved) != _normalize_telomere_receipt(actual):
        raise ToolError("missing or stale telomere receipt; run install.sh")
    if install and (old is None or upgrade or migrate):
        if old is not None:
            backup = safe_path(prefix, f"share/cgat/telomere/{tool}/receipts/{fingerprint(old)}.json")
            if backup.exists() and (backup.is_symlink() or json.loads(backup.read_bytes()) != old):
                raise ToolError("changed runtime backup")
            if not backup.exists():
                durable_json(backup, old)
        if (json.loads(receipt.read_bytes()) if receipt.exists() else None) != old:
            raise ToolError("telomere install raced against another writer")
        durable_json(receipt, actual)
    return _external_identity(actual, scope) if scope else actual
