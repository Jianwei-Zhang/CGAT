"""Locked refinement runtimes in the existing cgat-server environment.

Installation is explicit. Pipeline resolution is read-only and never downloads,
installs, substitutes another PATH tool, or accepts a different conda build.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import os

try:
    from runtime_verification import RuntimeIdentity, strict_verify
except ModuleNotFoundError:
    from .runtime_verification import RuntimeIdentity, strict_verify
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.request

LOCK_PATH = Path(__file__).resolve().parents[1] / "contracts/refinement-tools.lock.json"
TOOLS = ("degap", "tgsgapcloser", "quartet", "lrgapcloser")
RECEIPT = "conda-meta/cgat-refinement-runtime.json"
RECEIPTS_DIR = "share/cgat-refinement/receipts"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TOOL_DEPENDENCIES = {
    "degap": ("python", "samtools", "minimap2", "biopython", "pysam", "numpy", "matplotlib-base",
              "scipy", "hifiasm", "seqkit", "parallel", "ripgrep", "perl"),
    "tgsgapcloser": ("python", "samtools", "minimap2", "racon"),
    "quartet": ("python", "samtools", "minimap2"),
    "lrgapcloser": ("python", "samtools", "bwa", "perl"),
}
WRAPPER = b"""#!/usr/bin/env python3
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / "source"))
from quartet.main import main
main()
"""


class ToolError(ValueError):
    pass


class _ReceiptDict(dict):
    """Detailed runtime receipt dict carrying its validated environment prefix."""


def digest(path):
    # Stable-content memo is process-local, never a persistent stat-only cache.
    # Shared orchestration avoids re-reading the same packages for each tool.
    try:
        from run_orchestration import sha256_file
    except ModuleNotFoundError:
        from .run_orchestration import sha256_file
    return sha256_file(Path(path))


def fingerprint(value):
    if isinstance(value, RuntimeIdentity):
        return value.inventory_digest
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def current_platform():
    machine = platform.machine().lower()
    if platform.system() != "Linux" or machine not in {"x86_64", "amd64", "aarch64", "arm64"}:
        raise ToolError("refinement runtime supports Linux x86_64 and aarch64 only")
    return "linux-64" if machine in {"x86_64", "amd64"} else "linux-aarch64"


def load_lock(path=LOCK_PATH):
    lock = json.loads(Path(path).read_text())
    if (lock.get("schema") != "cgat.refinement-tool-lock" or lock.get("schema_version") != 1
            or set(lock.get("tools", {})) != set(TOOLS)):
        raise ToolError("unsupported refinement tool lock")
    return lock


def safe_path(root, relative):
    if not isinstance(relative, str) or not relative:
        raise ToolError("unsafe runtime artifact path")
    value = PurePosixPath(relative)
    if (value.is_absolute() or ".." in value.parts
            or "\\" in relative or value.as_posix() != relative):
        raise ToolError("unsafe runtime artifact path")
    result = Path(root) / relative
    if not result.resolve().is_relative_to(Path(root).resolve()):
        raise ToolError("runtime artifact resolves outside its installation")
    return result


def package_pin(definition, architecture):
    entries = definition.get("packages", {})
    return entries.get(architecture, entries.get("noarch"))


def directory_link(prefix, relative):
    path = safe_path(prefix, relative)
    if not path.is_symlink() or not path.is_dir():
        raise ToolError("installed directory link changed or disappeared: " + relative)
    return {"target": os.readlink(path),
            "resolved_directory": path.resolve().relative_to(Path(prefix).resolve()).as_posix()}


def verify_directory_links(runtime, prefix=None):
    """Check link structure, not target-directory timestamps or cache state."""
    prefix = Path(prefix or sys.prefix)
    for group in (runtime.get("tools", {}), runtime.get("dependencies", {})):
        for record in group.values():
            for relative, expected in record.get("directory_links", {}).items():
                if directory_link(prefix, relative) != expected:
                    raise ToolError("managed runtime directory link changed: " + relative)


def _source_backed_pyc(relative, members):
    """True when a conda-tracked __pycache__/*.pyc has its .py source in the same package."""
    path = PurePosixPath(relative)
    if path.parent.name != "__pycache__" or path.suffix != ".pyc":
        return False
    parts = path.name.split(".")
    if len(parts) < 3 or not parts[0] or parts[-1] != "pyc":
        return False
    source = (path.parent.parent / f"{parts[0]}.py").as_posix()
    return source in members


def strip_source_backed_pyc(record):
    """Drop legacy source-backed __pycache__/*.pyc hashes so existing receipts stay valid."""
    if not isinstance(record, dict) or not isinstance(record.get("files_sha256"), dict):
        return record
    files = record["files_sha256"]
    members = set(files)
    cleaned = {k: v for k, v in files.items() if not _source_backed_pyc(k, members)}
    if len(cleaned) == len(files):
        return record
    return {**record, "files_sha256": cleaned}


def package_receipt(prefix, name, definition, architecture):
    pin = package_pin(definition, architecture)
    records = []
    for path in (prefix / "conda-meta").glob(name + "-*.json"):
        record = json.loads(path.read_text())
        if record.get("name") == name:
            records.append(record)
    if len(records) != 1:
        raise ToolError(f"expected exactly one installed conda package: {name}")
    record = records[0]
    expected_version = pin["version"] if pin else definition["version"]
    if record.get("version") != expected_version:
        raise ToolError(f"{name} differs from pinned version {expected_version}; rerun install.sh")
    if pin and (record.get("build") != pin["build"] or record.get("sha256") != pin["sha256"]):
        raise ToolError(f"{name} conda build/archive differs from the tool lock; rerun install.sh")
    paths = record.get("paths_data", {}).get("paths")
    if not isinstance(paths, list) or not paths:
        raise ToolError(f"{name} lacks installed-content metadata; reinstall the managed environment")
    hashes, links = {}, {}
    members = {row.get("_path") for row in paths if isinstance(row, dict) and row.get("path_type") != "directory" and isinstance(row.get("_path"), str)}
    for row in paths:
        if row.get("path_type") == "directory":
            continue
        relative = row.get("_path")
        if isinstance(relative, str) and _source_backed_pyc(relative, members):
            continue
        path = safe_path(prefix, relative)
        if row.get("path_type") == "softlink" and path.is_dir():
            link = directory_link(prefix, relative)
            target = link["resolved_directory"].rstrip("/") + "/"
            if not any(name.startswith(target) for name in members):
                raise ToolError("directory link target has no owned package contents: " + relative)
            expected = row.get("sha256_in_prefix") or row.get("sha256")
            if expected not in {None, hashlib.sha256(b"").hexdigest(),
                                hashlib.sha256(os.fsencode(link["target"])).hexdigest()}:
                raise ToolError("unrecognized directory-link metadata identity: " + relative)
            links[relative] = link
            continue
        actual = digest(path)
        expected = row.get("sha256_in_prefix") or row.get("sha256")
        if expected and actual != expected:
            raise ToolError(f"installed {name} content changed: {relative}")
        if not expected and row.get("path_type") != "softlink":
            raise ToolError(f"installed {name} artifact has no content identity: {relative}")
        hashes[relative] = actual
    return {"name": name, "version": record["version"], "build": record["build"],
            "archive_sha256": record.get("sha256"), "license": record.get("license", "NOASSERTION"), "files_sha256": hashes, **({"directory_links": links} if links else {})}


def source_location(prefix, definition):
    variant = fingerprint({"archive": definition["archive"], "patches": definition.get("patches", [])})[:16]
    return safe_path(prefix, "share/cgat-refinement/quartet/" + definition["revision"] + "-" + variant)


def source_receipt(prefix, definition):
    root = source_location(prefix, definition)
    manifest = json.loads((root / "SOURCE.json").read_text())
    if (manifest.get("schema") != "cgat.refinement-installed-source" or manifest.get("schema_version") != 1
            or manifest.get("revision") != definition["revision"]
            or manifest.get("archive_sha256") != definition["archive"]["sha256"]
            or manifest.get("patches", []) != definition.get("patches", [])):
        raise ToolError("installed quarTeT source does not match the lock")
    expected = manifest.get("files_sha256", {})
    paths = [path for path in (root / "source").rglob("*") if path.is_file() or path.is_symlink()]
    actual = {}
    for path in paths:
        if path.is_symlink():
            raise ToolError("quarTeT source must not contain symlinks")
        actual[path.relative_to(root / "source").as_posix()] = digest(path)
    if not expected or actual != expected:
        raise ToolError("installed quarTeT source content changed")
    if (root / "quartet_runner.py").read_bytes() != WRAPPER:
        raise ToolError("quarTeT entrypoint changed")
    return {"version": definition["version"], "revision": definition["revision"],
            "archive_sha256": definition["archive"]["sha256"], "files_sha256": actual,
            "entrypoint_sha256": hashlib.sha256(WRAPPER).hexdigest(), "patches": definition.get("patches", []),
            "license": definition.get("license", {"spdx": "NOASSERTION"})}


def bundled_receipt(definition):
    root = Path(__file__).resolve().parent / "degap_core"
    path = root / "SOURCE.json"
    if digest(path) != definition["manifest_sha256"]:
        raise ToolError("bundled DEGAP source manifest differs from the lock")
    manifest = json.loads(path.read_text())
    if manifest.get("revision") != definition["revision"]:
        raise ToolError("bundled DEGAP revision differs from the lock")
    for relative, expected in manifest["files"].items():
        if digest(safe_path(root, relative)) != expected:
            raise ToolError(f"bundled DEGAP source changed: {relative}")
    python_files = {p.relative_to(root).as_posix() for p in root.rglob("*.py")}
    if python_files != {name for name in manifest["files"] if name.endswith(".py")}:
        raise ToolError("bundled DEGAP contains unpinned Python sources")
    return {"version": definition["version"], "revision": definition["revision"], "manifest_sha256": digest(path), "license": definition.get("license", {"spdx": "NOASSERTION"})}


def collect_receipt(prefix, lock, tool=None):
    if tool is not None and tool not in TOOLS:
        raise ToolError("unknown refinement tool")
    architecture = current_platform()
    tools = {}
    for name in ((tool,) if tool else TOOLS):
        definition = lock["tools"][name]
        if definition["distribution"] == "bundled":
            tools[name] = bundled_receipt(definition)
        elif definition["distribution"] == "source":
            tools[name] = source_receipt(prefix, definition)
        else:
            pin = package_pin(definition, architecture)
            if pin is None:
                raise ToolError(f"no locked {name} package for {architecture}")
            tools[name] = package_receipt(prefix, pin["name"], definition, architecture)
    dependencies = {name: package_receipt(prefix, name, definition, architecture)
                    for name, definition in lock["dependencies"].items()
                    if tool is None or name in TOOL_DEPENDENCIES[tool]}
    return {"schema": "cgat.refinement-runtime", "schema_version": 1,
            "platform": architecture, "lock_sha256": fingerprint(lock), "tools": tools, "dependencies": dependencies}


def _select(saved, tool):
    if tool is None:
        return saved
    return {**saved, "tools": {tool: saved["tools"][tool]},
            "dependencies": {k: saved["dependencies"][k] for k in TOOL_DEPENDENCIES[tool]}}


def _normalized(saved):
    return {**saved, **{group: {k: strip_source_backed_pyc(v) for k, v in saved[group].items()}
                        for group in ("tools", "dependencies")}}


def _is_valid_receipt(value):
    return (
        isinstance(value, dict)
        and value.get("schema") == "cgat.refinement-runtime"
        and value.get("schema_version") == 1
        and isinstance(value.get("platform"), str) and bool(value["platform"])
        and isinstance(value.get("lock_sha256"), str) and bool(_SHA256_RE.fullmatch(value["lock_sha256"]))
        and isinstance(value.get("tools"), dict)
        and isinstance(value.get("dependencies"), dict)
    )


def _has_tool_receipt(runtime, tool):
    if not isinstance(runtime, dict) or tool not in TOOL_DEPENDENCIES:
        return False
    tools_map = runtime.get("tools")
    deps_map = runtime.get("dependencies")
    if not isinstance(tools_map, dict) or tool not in tools_map or not isinstance(deps_map, dict):
        return False
    return all(dep in deps_map for dep in TOOL_DEPENDENCIES[tool])


def tool_runtime_identity(runtime, tool):
    """Project only the tool-scoped runtime identity, omitting cross-tool lock_sha256."""
    if tool not in TOOL_DEPENDENCIES:
        raise ToolError("unknown refinement tool")
    if not _has_tool_receipt(runtime, tool):
        return dict(runtime) if isinstance(runtime, dict) else runtime
    return {
        "schema": runtime.get("schema"),
        "schema_version": runtime.get("schema_version"),
        "platform": runtime.get("platform"),
        "tools": {tool: strip_source_backed_pyc(runtime["tools"][tool])},
        "dependencies": {
            dep: strip_source_backed_pyc(runtime["dependencies"][dep])
            for dep in TOOL_DEPENDENCIES[tool]
        },
    }


def tool_runtime_sha256(runtime, tool):
    """SHA-256 of the tool-scoped runtime identity, preserving full inventory hashes for RuntimeIdentity."""
    if tool not in TOOL_DEPENDENCIES:
        raise ToolError("unknown refinement tool")
    if isinstance(runtime, RuntimeIdentity):
        cached = getattr(runtime, "_tool_digests", None)
        if isinstance(cached, dict) and tool in cached:
            return cached[tool]
    return fingerprint(tool_runtime_identity(runtime, tool))


def _receipt_stamp(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@lru_cache(maxsize=2)
def _default_lock(stamp):
    lock = load_lock()
    return lock, fingerprint(lock)


def _runtime_index(saved):
    # Calculated at install, never by walking installed packages during resolution.
    compact = {**saved, **{group: {k: {key: value for key, value in row.items() if key != "files_sha256"}
                                    for k, row in saved[group].items()} for group in ("tools", "dependencies")}}
    digests = {"all": fingerprint(saved)}
    tool_digests = {}
    for name in saved["tools"]:
        digests[name] = fingerprint(_select(saved, name))
        if _has_tool_receipt(saved, name):
            tool_digests[name] = tool_runtime_sha256(saved, name)
    return {"compact": compact, "digests": digests, "tool_digests": tool_digests}


@lru_cache(maxsize=8)
def _read_index(path, stamp):
    try:
        index = json.loads(path.with_suffix(".index.json").read_bytes())
        if index.get("stamp") == list(stamp):
            if not isinstance(index.get("tool_digests"), dict):
                index.update(_runtime_index(_normalized(json.loads(path.read_bytes()))))
            return index
    except (FileNotFoundError, ValueError):
        pass
    # Older installations have only the detailed receipt. Build a read-only,
    # process-local index once per revision; no install rights are required.
    return _runtime_index(_normalized(json.loads(path.read_bytes())))


@lru_cache(maxsize=32)
def _read_receipt_cached(path_str, stamp):
    try:
        value = json.loads(Path(path_str).read_bytes())
    except (OSError, ValueError):
        return None
    return value if _is_valid_receipt(value) else None


def _receipts_directory(prefix):
    for relative in ("share", "share/cgat-refinement", RECEIPTS_DIR):
        candidate = prefix / relative
        if candidate.is_symlink():
            return None
    directory = prefix / RECEIPTS_DIR
    return directory if directory.is_dir() else None


def _archived_receipt_entries(prefix, directory):
    entries = []
    try:
        candidates = sorted(directory.glob("*.json"))
    except OSError:
        return ()
    for entry in candidates:
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if not entry.resolve().is_relative_to(prefix):
                continue
            entries.append((str(entry), _receipt_stamp(entry.stat())))
        except OSError:
            continue
    return tuple(entries)


def _match_archived_receipts(entries, tool, current_identity, current_tool_sha):
    matched = set()
    for entry_str, stamp in entries:
        old = _read_receipt_cached(entry_str, stamp)
        if old is None or not _has_tool_receipt(old, tool):
            continue
        old_selected = _select(old, tool)
        old_identity = tool_runtime_identity(old_selected, tool)
        if current_identity is not None:
            is_equal = old_identity == current_identity
        elif current_tool_sha is not None:
            is_equal = fingerprint(old_identity) == current_tool_sha
        else:
            is_equal = False
        if is_equal:
            matched.add(fingerprint(old_selected))
            matched.add(fingerprint(_select(_normalized(old), tool)))
    return frozenset(matched)


@lru_cache(maxsize=32)
def _equivalent_for_live_receipt(prefix_str, tool, runtime_fp, live_stamp, entries):
    live = _read_receipt_cached(str(Path(prefix_str) / RECEIPT), live_stamp)
    if live is None or not _has_tool_receipt(live, tool):
        return None
    live_selected = _select(live, tool)
    live_norm_selected = _select(_normalized(live), tool)
    if runtime_fp not in {fingerprint(live_selected), fingerprint(live_norm_selected)}:
        return None
    current_identity = tool_runtime_identity(live_selected, tool)
    return _match_archived_receipts(entries, tool, current_identity, None)


def equivalent_tool_runtime_sha256s(prefix, runtime, tool) -> frozenset[str]:
    """Return runtime receipt digests cryptographically equivalent for this tool.

    Always includes fingerprint(runtime) and tool_runtime_sha256(runtime, tool).
    When runtime is a real receipt, scans prior archived receipts under
    prefix/share/cgat-refinement/receipts/ and includes a prior per-tool digest
    only when platform, tools[tool], and every dependency in TOOL_DEPENDENCIES[tool]
    match bit-for-bit after stripping source-backed __pycache__/*.pyc entries.
    """
    if tool not in TOOL_DEPENDENCIES:
        raise ToolError("unknown refinement tool")
    prefix = Path(prefix or sys.prefix).resolve()
    runtime_fp = fingerprint(runtime)
    tool_sha = tool_runtime_sha256(runtime, tool)
    accepted = {runtime_fp, tool_sha}
    if not _has_tool_receipt(runtime, tool):
        return frozenset(accepted)
    receipts_dir = _receipts_directory(prefix)
    if receipts_dir is None:
        return frozenset(accepted)
    entries = _archived_receipt_entries(prefix, receipts_dir)
    if not entries:
        return frozenset(accepted)
    if isinstance(runtime, RuntimeIdentity):
        live_path = prefix / RECEIPT
        if not live_path.is_symlink() and live_path.is_file():
            try:
                live_stamp = _receipt_stamp(live_path.stat())
            except OSError:
                live_stamp = None
            if live_stamp is not None:
                matched = _equivalent_for_live_receipt(str(prefix), tool, runtime_fp, live_stamp, entries)
                if matched is not None:
                    accepted.update(matched)
                    return frozenset(accepted)
        cached_digests = getattr(runtime, "_tool_digests", None)
        if isinstance(cached_digests, dict) and tool in cached_digests:
            accepted.update(_match_archived_receipts(entries, tool, None, cached_digests[tool]))
        return frozenset(accepted)
    current_identity = tool_runtime_identity(runtime, tool)
    accepted.update(_match_archived_receipts(entries, tool, current_identity, None))
    return frozenset(accepted)


def _tool_lock_sha256(lock, name):
    # Keep recipe/driver patches and every applicable dependency pin bound.
    definition = dict(lock["tools"][name])
    if name == "degap":
        definition.pop("revision")
        definition.pop("manifest_sha256")
    return fingerprint({**lock, "tools": {name: definition}, "dependencies": {
        dep: lock["dependencies"][dep] for dep in TOOL_DEPENDENCIES[name]
    }})


def _compatible_lock(index, lock, names):
    scopes = index.get("tool_locks")
    if scopes:
        return all(scopes.get(name) == _tool_lock_sha256(lock, name) for name in names)
    # Legacy receipts don't carry per-tool lock hashes. Reconstruct the exact
    # installed lock, replacing ONLY the two bundled source pins.
    saved = index["compact"]
    old = saved["tools"].get("degap", {})
    prior = deepcopy(lock)
    for key in ("revision", "manifest_sha256"):
        prior["tools"]["degap"][key] = old.get(key)
    return fingerprint(prior) == saved["lock_sha256"]


def _check_package(record, definition, architecture, name):
    pin = package_pin(definition, architecture)
    if (record.get("name") != name
            or record.get("version") != (pin or definition)["version"]
            or (pin and (record.get("build") != pin["build"]
                         or record.get("archive_sha256") != pin["sha256"]))):
        raise ToolError(f"stale {name} conda package identity; rerun install.sh")


def _check_binary(prefix, name, record):
    relative = "bin/" + name
    path = safe_path(prefix, relative)
    files = record.get("files_sha256", {})
    expected = files.get(relative) or files.get(path.resolve().relative_to(prefix).as_posix())
    if not path.is_file() or not os.access(path, os.X_OK) or digest(path) != expected:
        raise ToolError(f"missing or changed managed {name} binary")


def check_managed_binaries(prefix, records, definitions, architecture):
    for name, record in records.items():
        _check_package(record, definitions[name], architecture, name)
        if name in ("python", "samtools", "minimap2", "racon", "bwa", "perl"):
            _check_binary(prefix, name, record)


@lru_cache(maxsize=8)
def _selected_inventory(path, stamp, tool):
    installed = _read_receipt_cached(str(path), stamp)
    names = (tool,) if tool else TOOLS
    if installed is None or not all(_has_tool_receipt(installed, name) for name in names):
        raise ToolError("incomplete refinement runtime receipt")
    return _normalized(_select(installed, tool))


@lru_cache(maxsize=8)
def _updated_index(path, stamp, tool, tag, source_json):
    # Hash the full dependency inventory once per receipt and live source,
    # not on every resolve. Leave the installed receipt and cached rows intact.
    saved = _selected_inventory(path, stamp, tool)
    rows = dict(saved["tools"], degap=json.loads(source_json))
    return _runtime_index(dict(saved, tools=rows, lock_sha256=tag))


def _revalidate_selected(path, stamp, lock, tool, names, index):
    saved = _selected_inventory(path, stamp, tool)
    prefix = path.parents[1]
    check_managed_binaries(prefix, saved["dependencies"], lock["dependencies"], saved["platform"])
    for name in names:
        definition = lock["tools"][name]
        if name == "degap":
            source = bundled_receipt(definition)
            index = _updated_index(path, stamp, tool, fingerprint(lock), json.dumps(source, sort_keys=True))
        elif name == "quartet":
            if source_receipt(prefix, definition) != saved["tools"][name]:
                raise ToolError("stale quarTeT source identity")
        else:
            pin = package_pin(definition, saved["platform"])
            if not pin or package_receipt(prefix, pin["name"], definition, saved["platform"]) != saved["tools"][name]:
                raise ToolError(f"stale {name} package identity")
    return index


_COMMANDS = {"tgsgapcloser": "tgsgapcloser", "lrgapcloser": "LR_Gapcloser.sh"}
_BUNDLE = Path(__file__).resolve().parent / "degap_core"
_BUNDLE_PROBES = ("SOURCE.json", "bin/AutoGapfiller.py", "bin/TelSeekerPart2.py")


def _entrypoint_files(prefix, name):
    if name in _COMMANDS:
        yield prefix / "bin" / _COMMANDS[name]
    if name == "degap":
        for relative in _BUNDLE_PROBES:
            yield _BUNDLE / relative
    for dep in ("python", "samtools", "minimap2"):
        if dep in TOOL_DEPENDENCIES[name]:
            yield prefix / "bin" / dep


def _entrypoint_stamps(prefix, name):
    # Same trust boundary as the installer index: if a probe moved or changed,
    # compare its content with the detailed receipt instead of trusting its path.
    return [list(_receipt_stamp(path.stat())) if path.is_file() else None
            for path in _entrypoint_files(prefix, name)]


@lru_cache(maxsize=16)
def _verify_entrypoint_content(prefix, name, receipt_stamp, probes):
    detailed = _read_receipt_cached(str(prefix / RECEIPT), receipt_stamp)
    if not _has_tool_receipt(detailed, name):
        raise ToolError("incomplete refinement runtime receipt")
    record = detailed["tools"][name]
    if name == "degap":
        bundled_receipt(record)
    for path in _entrypoint_files(prefix, name):
        if path.parent != prefix / "bin":
            continue
        owner = record if path.name == _COMMANDS.get(name) else detailed["dependencies"][path.name]
        _check_binary(prefix, path.name, owner)


def _check_entrypoint(prefix, lock, name, saved):
    definition = lock["tools"][name]
    record = saved["tools"][name]
    if name in _COMMANDS:
        pin = package_pin(definition, saved["platform"])
        if pin is None:
            raise ToolError(f"stale {name} package identity")
        _check_package(record, definition, saved["platform"], pin["name"])
        executable = prefix / "bin" / _COMMANDS[name]
    else:
        executable = prefix / "bin/python"
        script = (source_location(prefix, definition) / "quartet_runner.py" if name == "quartet" else
                  Path(__file__).parent / "degap_core/bin/AutoGapfiller.py")
        if record.get("revision") != definition["revision"] or not script.is_file() or not os.access(script, os.R_OK):
            raise ToolError(f"missing {name} runtime: {script}")
    if name == "quartet" and (record.get("archive_sha256") != definition["archive"]["sha256"]
                              or record.get("patches", []) != definition.get("patches", [])
                              or record.get("entrypoint_sha256") != digest(script)):
        raise ToolError("stale quarTeT runtime identity")
    if name == "degap":
        if record.get("manifest_sha256") != definition["manifest_sha256"]:
            raise ToolError("stale DEGAP source identity")
        mapper = prefix / "bin/minimap2"
        if not mapper.is_file() or not os.access(mapper, os.X_OK):
            raise ToolError("missing managed minimap2")
    if (record.get("version") != definition["version"]
            or not executable.is_file() or not os.access(executable, os.X_OK)):
        raise ToolError(f"missing or stale {name} runtime: {executable}")


def validate_runtime(prefix=None, lock=None, tool=None):
    prefix = Path(prefix or sys.prefix).resolve()
    strict = strict_verify()
    if strict:
        lock = lock or load_lock()
    elif lock is None:
        lock, tag = _default_lock(_receipt_stamp(LOCK_PATH.stat()))
    else:
        tag = fingerprint(lock)
    path = prefix / RECEIPT
    if not path.is_file():
        raise ToolError("refinement runtime is not installed in the active environment; run install.sh and activate cgat-server")
    if tool is not None and tool not in TOOLS:
        raise ToolError("unknown refinement tool")
    if strict:
        saved = _normalized(_select(json.loads(path.read_bytes()), tool))
        actual = _ReceiptDict(collect_receipt(prefix, lock, tool))
        actual._prefix = prefix
        if saved != actual:
            raise ToolError("refinement runtime receipt is stale or its content changed; rerun install.sh")
    else:
        stamp = _receipt_stamp(path.stat())
        index = _read_index(path, stamp)
        saved = index["compact"]
        names = (tool,) if tool else TOOLS
        if (not _is_valid_receipt(saved) or saved["platform"] != current_platform()
                or not all(_has_tool_receipt(saved, name) for name in names)):
            raise ToolError("stale refinement runtime receipt; rerun install.sh")
        changed = saved["lock_sha256"] != tag
        if changed:
            if not _compatible_lock(index, lock, names):
                raise ToolError("stale refinement runtime receipt; rerun install.sh")
            index = _revalidate_selected(path, stamp, lock, tool, names, index)
        saved = _select(index["compact"], tool)
        for name in names:
            _check_entrypoint(prefix, lock, name, saved)
            if not changed:
                probes = _entrypoint_stamps(prefix, name)
                if probes != index.get("entrypoint_stamps", {}).get(name) or None in probes:
                    _verify_entrypoint_content(prefix, name, stamp, tuple(tuple(p or ()) for p in probes))
        actual = RuntimeIdentity(deepcopy(saved), index["digests"][tool or "all"])
        actual._tool_digests = {name: index["tool_digests"][name] for name in names}
        actual._prefix = prefix
    expected = (prefix / "bin/samtools").resolve()
    located = shutil.which("samtools")
    if not expected.is_file() or not os.access(expected, os.X_OK) or not located or Path(located).resolve() != expected:
        raise ToolError("FASTA indexing must use the managed samtools; activate cgat-server rather than substituting PATH tools")
    return actual


def install_source(prefix, definition, archive=None):
    destination = source_location(prefix, definition)
    if destination.exists():
        source_receipt(prefix, definition)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=destination.parent) as temporary:
        temporary = Path(temporary)
        downloaded = temporary / "source.tar.gz"
        if archive:
            shutil.copyfile(archive, downloaded)
        else:
            with urllib.request.urlopen(definition["archive"]["url"], timeout=120) as response, downloaded.open("xb") as output:
                shutil.copyfileobj(response, output)
        if digest(downloaded) != definition["archive"]["sha256"]:
            raise ToolError("quarTeT archive checksum differs from the pinned source")
        stage = temporary / "runtime"
        source = stage / "source"
        source.mkdir(parents=True)
        with tarfile.open(downloaded) as tar:
            members = tar.getmembers()
            top = {PurePosixPath(member.name).parts[0] for member in members if member.name}
            if len(top) != 1:
                raise ToolError("source archive must contain one root directory")
            for member in members:
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ToolError("source archive links/devices are not allowed")
                relative = PurePosixPath(member.name).relative_to(next(iter(top))).as_posix()
                target = safe_path(source, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as input_stream, target.open("xb") as output:
                    shutil.copyfileobj(input_stream, output)
        for patch in definition.get("patches", []):
            target = safe_path(source, patch["file"])
            if digest(target) != patch["before_sha256"]:
                raise ToolError("quarTeT compatibility patch source differs from its pin")
            text = target.read_text()
            if text.count(patch["old"]) != 1:
                raise ToolError("quarTeT compatibility patch does not match exactly once")
            target.write_text(text.replace(patch["old"], patch["new"]))
            if digest(target) != patch["after_sha256"]:
                raise ToolError("quarTeT compatibility patch output differs from its pin")
        manifest = {"schema": "cgat.refinement-installed-source", "schema_version": 1,
                    "revision": definition["revision"], "archive_sha256": definition["archive"]["sha256"],
                    "patches": definition.get("patches", []),
                    "files_sha256": {path.relative_to(source).as_posix(): digest(path) for path in sorted(source.rglob("*")) if path.is_file()}}
        (stage / "SOURCE.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
        (stage / "quartet_runner.py").write_bytes(WRAPPER)
        # Never overwrite a different or concurrently created installation.
        if destination.exists():
            raise ToolError("quarTeT installation appeared concurrently; rerun verification")
        os.rename(stage, destination)
    source_receipt(prefix, definition)


def _archive_prior_receipt(prefix, target):
    if target.is_symlink():
        raise ToolError("refinement runtime receipt must not be a symlink")
    if target.exists() and not target.is_file():
        raise ToolError("refinement runtime receipt must be a regular file")
    if not target.is_file():
        return
    try:
        old = json.loads(target.read_bytes())
    except (OSError, ValueError):
        return
    if not _is_valid_receipt(old):
        return
    for relative in ("share", "share/cgat-refinement", RECEIPTS_DIR):
        if (prefix / relative).is_symlink():
            raise ToolError("refinement runtime receipt archive directory must not be a symlink")
    normalized_old = _normalized(old)
    backup = safe_path(prefix, f"{RECEIPTS_DIR}/{old['lock_sha256']}-{fingerprint(normalized_old)[:16]}.json")
    if backup.is_symlink():
        raise ToolError("refinement runtime receipt backup must not be a symlink")
    if backup.exists():
        if not backup.is_file():
            raise ToolError("refinement runtime receipt backup must be a regular file")
        try:
            existing = json.loads(backup.read_bytes())
        except ValueError as error:
            raise ToolError("refinement runtime receipt backup was altered") from error
        if not _is_valid_receipt(existing) or _normalized(existing) != normalized_old:
            raise ToolError("refinement runtime receipt backup was altered")
        return
    backup.parent.mkdir(parents=True, exist_ok=True)
    _write_receipt(backup, old)


def install_runtime(prefix=None, lock=None, archive=None):
    prefix = Path(prefix or sys.prefix).resolve()
    lock = lock or load_lock()
    if not (prefix / "conda-meta").is_dir():
        raise ToolError("refinement tools must be installed inside the shared conda environment")
    install_source(prefix, lock["tools"]["quartet"], archive)
    probes = {name: _entrypoint_stamps(prefix, name) for name in TOOLS}
    receipt = collect_receipt(prefix, lock)
    target = prefix / RECEIPT
    _archive_prior_receipt(prefix, target)
    stamp = _write_receipt(target, receipt)
    _write_receipt(target.with_suffix(".index.json"), {
        "stamp": stamp, **_runtime_index(receipt), "entrypoint_stamps": probes,
        "tool_locks": {name: _tool_lock_sha256(lock, name) for name in receipt["tools"]},
    })
    return receipt


def _write_receipt(target, receipt):
    fd, temporary = tempfile.mkstemp(prefix=".refinement-", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(receipt, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, target)
            return _receipt_stamp(os.fstat(stream.fileno()))
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--quartet-archive", type=Path, help="installer-only offline copy; checksum still required")
    parser.add_argument("--telomere-tools", help="verify/install only these terminal refiners, or all")
    args = parser.parse_args()
    try:
        if args.telomere_tools is not None:
            from telomere_config import selection
            from telomere_tools import TOOLS as TEL, resolve
            if args.quartet_archive: raise ToolError("--quartet-archive is gap-only")
            names = TEL if args.telomere_tools == "all" else selection(args.telomere_tools)
            print(json.dumps({name:fingerprint(resolve(name,install=args.install)) for name in names},sort_keys=True))
            return
        if args.quartet_archive and not args.install:
            raise ToolError("--quartet-archive requires --install")
        receipt = install_runtime(archive=args.quartet_archive) if args.install else validate_runtime()
        print(json.dumps({"status": "installed" if args.install else "verified", "platform": receipt["platform"],
                          "tools": {name: row["version"] for name, row in receipt["tools"].items()},
                          "runtime_sha256": fingerprint(receipt)}, sort_keys=True))
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        parser.exit(2, f"ERROR: refinement environment: {error}\n")


if __name__ == "__main__":
    main()
