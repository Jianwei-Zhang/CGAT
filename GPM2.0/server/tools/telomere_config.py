"""Optional, downstream-only enrollment. Never inferred on an existing workspace."""

import csv
import io
import re
from refinement_config import ConfigError, json_file, SCRIPT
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


TOOLS = ("telseeker", "teloclip", "telocomp")
OPTIONS = {"--telomere-tools"}
HOME = ".runtime/telomere"
UNIT = "telomere_refinement"
COMMAND = ".runtime/commands/run_telomere_refinement.sh"


def selection(value):
    if value == "none":
        return []
    parts = TOOLS if value == "all" else value.split(",")
    if len(set(parts)) != len(parts) or set(parts) - set(TOOLS):
        raise ConfigError("expected unique telomere tools: " + ",".join(TOOLS) + " or none")
    return [t for t in TOOLS if t in parts]


def selector(value):
    if value not in ("auto", "lgz", *("gap:" + t for t in GAP)):
        raise ConfigError("invalid telomere baseline: " + value)
    return value


def save(root, options, run, groups, *, fresh=False, standalone=False):
    layout = WorkspaceLayout.detect(root)
    if not re.fullmatch(r"[\w.-]+", run) or run in (".", ".."):
        raise ConfigError("invalid telomere run id")
    path = layout.path(HOME + "/config.json")
    old = json_file(path) if path.exists() or path.is_symlink() else None
    explicit = bool(OPTIONS & options.keys())
    if not (
        old or explicit or standalone or (fresh and any(groups.values()) and "--gapfill-tools" not in options)
    ):
        return None
    if not layout.project_delivery:
        raise ConfigError("telomere refinement requires a project-output v2 workspace")
    if old and (old.get("schema") != "cgat.telomere-config.v1" or not selection(old["tools"])):
        raise ConfigError("invalid saved telomere configuration")
    pick = options.get("--telomere-tools", [[(old or {}).get("tools", "telseeker")]])[-1][0]
    base = selector(options.get("--baseline", [["auto"]])[-1][0]) if standalone else "auto"
    selected = selection(pick)
    if selected and not any(groups.values()):
        raise ConfigError("selected telomere tools require typed reads")
    if not selected and not old:
        return None
    config = dict(
        schema="cgat.telomere-config.v1",
        tools=",".join(selected) if selected else old["tools"],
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


def load(layout, run):
    req = json_file(layout.path(f"{HOME}/requests/{run}.json"))
    sha = req["configuration_sha256"]
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ConfigError("invalid config fingerprint")
    cfg = json_file(layout.path(f"{HOME}/configurations/{sha}.json"))
    if (
        req["schema"] != "cgat.telomere-request.v1"
        or req["run_id"] != run
        or fingerprint(cfg) != sha
        or req["groups"] != cfg["groups"]
        or req["baseline"] != selector(req["baseline"])
        or req["selected"] not in ([], selection(cfg["tools"]))
    ):
        raise ConfigError("invalid telomere request binding")
    return req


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
