"""Downstream telomere enrollment and immutable per-invocation requests."""

import csv
import io
import re
from refinement_config import ConfigError, json_file, requested_read_groups, resolve, save_request, SCRIPT, TYPED_READ_OPTIONS
from refinement_tools import TOOLS as GAP, fingerprint
from run_orchestration import atomic_write_json, sha256_file
from workspace_layout import WorkspaceLayout
from workspace_migration import ensure_directory, sync_directories
from tempfile import NamedTemporaryFile
from pathlib import Path
import os


def durable_bytes(path, data):
    ensure_directory(path.parent)
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, path)
            sync_directories(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


TOOLS = ("degap", "teloclip", "telocomp")
OPTIONS = {"--telomere-tools"}
HOME = ".runtime/telomere"
UNIT = "telomere_refinement"
COMMAND = ".runtime/commands/run_telomere_refinement.sh"


def canonical_tool(name):
    return "degap" if name == "telseeker" else name


def selection(value):
    if value == "none":
        return []
    parts = TOOLS if value == "all" else [canonical_tool(name) for name in value.split(",")]
    if len(set(parts)) != len(parts) or set(parts) - set(TOOLS):
        raise ConfigError("expected unique telomere tools: " + ",".join(TOOLS) + " or none")
    return [t for t in TOOLS if t in parts]


def selector(value):
    if value not in ("auto", "lgz", *("gap:" + t for t in GAP)):
        raise ConfigError("invalid telomere baseline: " + value)
    return value


def save_run_requests(root, options, run, *, fresh=False, saved_reads=None):
    # Capture the old Gap settings under the launcher lock: save_request replaces
    # them with this invocation's reads. Keep the Gap-before-telomere write order.
    previous_gap = None
    if not fresh and TYPED_READ_OPTIONS.intersection(options) and not (OPTIONS | {"--gapfill-tools"}).intersection(options):
        previous_gap, _ = resolve(root, {}, saved_reads=saved_reads)
    gap = save_request(root, options, run, saved_reads=saved_reads)
    return save(root, options, run, (gap or {}).get("groups", {}), fresh=fresh, previous_gap=previous_gap)


def save(root, options, run, groups, *, fresh=False, standalone=False, previous_gap=None):
    layout = WorkspaceLayout.detect(root)
    groups = requested_read_groups(options, groups)
    if not re.fullmatch(r"[\w.-]+", run) or run in (".", ".."):
        raise ConfigError("invalid telomere run id")
    path = layout.path(HOME + "/config.json")
    old = json_file(path) if path.exists() or path.is_symlink() else None
    explicit = bool(OPTIONS & options.keys())
    opt_out = layout.path(HOME + "/default-opt-out.json")
    if old is None and not explicit and not standalone:
        if "--gapfill-tools" in options or not any(groups.values()):
            return None
        if not fresh:
            if (not layout.project_delivery or not TYPED_READ_OPTIONS.intersection(options)
                    or opt_out.exists() or opt_out.is_symlink()):
                return None
            if previous_gap is None:
                previous_gap, _ = resolve(root, {})
            if any(previous_gap["groups"].values()) or previous_gap["tools"] is not None:
                return None  # An established Gap-only workspace must opt in explicitly.
    if not layout.project_delivery:
        raise ConfigError("telomere refinement requires a project-output v2 workspace")
    if old and (old.get("schema") != "cgat.telomere-config.v1" or not selection(old["tools"])):
        raise ConfigError("invalid saved telomere configuration")
    pick = options.get("--telomere-tools", [[(old or {}).get("tools", "degap")]])[-1][0]
    base = selector(options.get("--baseline", [["auto"]])[-1][0]) if standalone else "auto"
    selected = selection(pick)
    if selected and not any(groups.values()):
        raise ConfigError("selected telomere tools require typed reads")
    if not selected and not old:
        # With no reads yet, the Gap settings alone cannot distinguish -tt none
        # from an ordinary LGZ-only launch. Do not enroll or add a plan unit.
        if explicit and not any(groups.values()) and not (opt_out.exists() or opt_out.is_symlink()):
            atomic_write_json(opt_out, {"run_id": run})
        return None
    config = dict(
        schema="cgat.telomere-config.v1",
        tools=",".join(selected or selection(old["tools"])),
        groups=groups,
    )
    sha = fingerprint(config)
    request = dict(
        schema="cgat.telomere-request.v1",
        run_id=run,
        configuration_sha256=sha,
        selected=selected,
        groups=groups,
        baseline=base,
    )
    for key, value in [("configurations/" + sha, config), ("requests/" + run, request)]:
        target = layout.path(f"{HOME}/{key}.json")
        if target.exists() or target.is_symlink():
            if json_file(target) != value:
                raise ConfigError("modified immutable telomere configuration or request")
        else:
            atomic_write_json(target, value)
    if config != old:
        atomic_write_json(path, config)
    return request


def load_record(layout, run):
    """Validate the stored spelling before hashing or interpreting a historical receipt."""
    req = json_file(layout.path(f"{HOME}/requests/{run}.json"))
    sha = req["configuration_sha256"]
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ConfigError("invalid config fingerprint")
    cfg = json_file(layout.path(f"{HOME}/configurations/{sha}.json"))
    expected = selection(cfg["tools"])
    if "telseeker" in cfg["tools"].split(","):
        expected = ["telseeker" if name == "degap" else name for name in expected]
    if (
        req["schema"] != "cgat.telomere-request.v1"
        or req["run_id"] != run
        or fingerprint(cfg) != sha
        or req["groups"] != cfg["groups"]
        or req["baseline"] != selector(req["baseline"])
        or req["selected"] not in ([], expected)
    ):
        raise ConfigError("invalid telomere request binding")
    return req


def load(layout, run):
    req = load_record(layout, run)
    return dict(req, selected=[canonical_tool(tool) for tool in req["selected"]])


def ensure_plan(root):
    layout = WorkspaceLayout.detect(root)
    if not layout.path(HOME + "/config.json").exists():
        return
    path = layout.path(".run_all/plan.tsv")
    with path.open(newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        rows = list(reader)
        fields = reader.fieldnames
    if fields != ["unit_id", "command_relpath", "detail_log_relpath"] or path.is_symlink():
        raise ConfigError("unsupported or linked telomere execution plan")
    ids = [r["unit_id"] for r in rows]
    if "finalize_evidence" not in ids:
        return
    pos = ids.index("finalize_evidence") + 2
    if ids[pos - 1 : pos] != ["refinement"]:
        raise ConfigError("missing gap refinement plan unit")
    row = dict(unit_id=UNIT, command_relpath=COMMAND, detail_log_relpath=".runtime/logs/run_all.log")
    script = layout.path(COMMAND)
    data = (
        SCRIPT.replace("post_lgz_refinement", "post_lgz_telomere_refinement")
        .replace(".runtime/prepared", layout.relative(".lib"))
        .encode()
    )
    if script.is_symlink() or (script.exists() and script.read_bytes() != data):
        raise ConfigError("customized telomere command")
    if UNIT in ids and (ids.count(UNIT) != 1 or rows[pos : pos + 1] != [row]):
        raise ConfigError("customized telomere plan")
    if not script.exists():
        durable_bytes(script, data)
        script.chmod(0o755)
    if UNIT not in ids:
        durable_bytes(layout.path(f"{HOME}/plans/{sha256_file(path)}.tsv"), path.read_bytes())
        rows.insert(pos, row)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fields, delimiter="\t", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
        durable_bytes(path, buf.getvalue().encode())
