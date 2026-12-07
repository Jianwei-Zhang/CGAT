#!/usr/bin/env python3
"""Publish approved terminal additions against one committed LGZ/gap parent."""

import argparse
import csv
import os
from pathlib import Path
import sys
from refinement_config import resolve as reads_config, json_file
from post_lgz_refinement import ParentLock, run_child_group
from refinement_batch import check_seal
from refinement_commit import inventory
from refinement_tools import fingerprint
from run_all_runner import WorkspaceLock, new_run_id
from run_orchestration import sha256_file
from run_resources import execution_threads
from workspace_layout import WorkspaceLayout
from telomere_batch import run
from telomere_catalog import current, catalog_rows
from telomere_config import HOME, save, load_record, canonical_tool


def validate_completion(root, run_id):
    try:
        layout = WorkspaceLayout.detect(root)
        req = load_record(layout, run_id)
        done = json_file(layout.path(f"{HOME}/completions/{run_id}.json"))
        if done.get("request_sha256") != fingerprint(req) or done["exit_code"] != 0:
            raise ValueError("request not completed")
        if not req["selected"] and done.get("status") == "not_requested":
            return True, "disabled"
        p = current(layout)
        reused = done.get("reused_from_run_id")
        owner_ok = bool(
            p
            and (
                p["run_id"] == run_id
                or (isinstance(reused, str) and reused == p["run_id"] and p.get("exit_code") == 0)
            )
        )
        if (
            not p
            or p["batch"] != done["batch"]
            or not owner_ok
            or set(p["tools"]) not in (set(req["selected"]), {canonical_tool(t) for t in req["selected"]})
        ):
            raise ValueError("not current batch")
        if isinstance(reused, str) and any(r.get("status") == "published" for r in p["tools"].values()):
            requested_reads = {f for group in (req.get("groups") or {}).values() for f in group}
            if not requested_reads.issubset(p.get("seal") or {}):
                raise ValueError("reused telomere batch missing requested reads seal")
        schema = p.get("schema")
        if schema not in ("cgat.telomere-batch.v1", "cgat.telomere-batch.v2"):
            raise ValueError("unsupported telomere batch schema")
        if (
            inventory(layout.path(p["report"])) != p["report_files"]
            or done["sha256"] != sha256_file(layout.path(f"{HOME}/batch-publication/{p['batch']}.json"))
        ):
            raise ValueError("changed batch artifacts")
        if schema == "cgat.telomere-batch.v1":
            if sha256_file(layout.path(p["collection"])) != p["archive_sha256"]:
                raise ValueError("changed v1 telomere collection")
        else:
            if p.get("collection") is not None or p.get("archive_sha256") is not None:
                raise ValueError("v2 telomere batch must not bind a separate public collection")
            imm_map = p.get("immutable_variants")
            if not isinstance(imm_map, dict):
                raise ValueError("missing immutable telomere variants")
            expected_keys = {
                "tel-" + p["parent"]["parent_id"] + "-" + tool
                for tool, r in p["tools"].items()
                if r["status"] == "published"
            }
            if set(imm_map) != expected_keys:
                raise ValueError("immutable telomere variants disagree with published tools")
            for k, imm in imm_map.items():
                if inventory(layout.path(imm["dir"])) != imm["inventory"]:
                    raise ValueError("changed immutable telomere publication: " + k)
                if imm.get("patch_sha256") is not None:
                    if not imm.get("patch_rel") or sha256_file(layout.path(imm["patch_rel"])) != imm["patch_sha256"]:
                        raise ValueError("changed immutable telomere patch FASTA: " + k)
        from job_final_catalog import _read_catalog
        from telomere_catalog import valid_key

        auto, _ = _read_catalog(layout)
        if [r for r in auto if valid_key(r[0])] != catalog_rows(layout):
            raise ValueError("changed telomere catalog")
        from telomere_report import extract_batch

        html = layout.path("06_report/report.html").read_text(encoding="utf-8")
        if extract_batch(html) != p["batch"]:
            raise ValueError("missing telomere overview")
        for tool, r in p["tools"].items():
            if r["status"] == "published":
                k = "tel-" + p["parent"]["parent_id"] + "-" + tool
                if (
                    inventory(layout.path("05_final/details/telomere/" + k))
                    != p["publications"][k]["inventory"]
                ):
                    raise ValueError("changed genome details")
        check_seal(p["seal"])
        return True, "verified telomere batch"
    except (OSError, ValueError, TypeError, KeyError) as e:
        return False, str(e)


def validate_projection(root, batch):
    """Verify the separate projection receipt binding a Tel batch to committed project delivery."""
    try:
        layout = WorkspaceLayout.detect(root)
        receipt = json_file(layout.path(f"{HOME}/projection/{batch}.json"))
        if receipt.get("schema") != "cgat.telomere-projection.v1" or receipt.get("batch") != batch:
            raise ValueError("invalid telomere projection receipt")
        committed = json_file(layout.path(".runtime/refinement/project-delivery/committed.json"))
        if (
            committed.get("generation") != receipt.get("generation")
            or committed.get("files", {}).get("auto", {}).get("sha256") != receipt.get("auto_patch_sha256")
        ):
            raise ValueError("telomere projection receipt disagrees with committed project delivery")
        return True, "verified telomere project delivery projection"
    except (OSError, ValueError, TypeError, KeyError) as e:
        return False, str(e)


try:
    import resource_telemetry as telemetry
except ImportError:  # an older prepared runtime has no observer
    telemetry = None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("--server-dir", required=True, type=Path)
    ap.add_argument("--threads", "-t", type=int)
    ap.add_argument("--tel-tools", "-tt", "--telomere-tools", help="degap (default; alias telseeker), teloclip, telocomp; CSV, all, or none")
    ap.add_argument("--baseline", help="auto (default), lgz, or gap:<tool>")
    ap.add_argument("--gap-tools", "-gt", "--gapfill-tools", help=argparse.SUPPRESS)
    for kind in ("hifi", "ont"):
        ap.add_argument("--" + kind, nargs="+", action="extend")
    ap.add_argument("--runner-owned", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--standalone-child", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--configure-prepare", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--fresh", choices=("0", "1"), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    root = a.server_dir.resolve()
    layout = WorkspaceLayout.detect(root)
    opts = {
        "--" + k: [[str(Path(v).resolve())] for v in getattr(a, k)] for k in ("hifi", "ont") if getattr(a, k)
    }
    for k, v in [
        ("--telomere-tools", a.tel_tools),
        ("--baseline", a.baseline),
        ("--gapfill-tools", a.gap_tools),
    ]:
        if v is not None:
            opts[k] = [[v]]
    if a.gap_tools and not a.configure_prepare:
        ap.error("this stage does not run gap tools; use --baseline to select a publication")
    if a.threads is not None and a.threads < 1:
        ap.error("positive thread budget required")
    if a.runner_owned and (opts or a.configure_prepare):
        ap.error("runner-owned stage uses only recorded options")
    run_id = os.environ["GPM_REPORT_RUN_ID"] if a.runner_owned else new_run_id()
    lock = ParentLock(root, run_id) if a.runner_owned else WorkspaceLock(root, run_id)
    if not a.runner_owned:
        lock.acquire()
    session = telemetry.open_session(root, run_id, "tel_standalone", attached=a.runner_owned, threads=a.threads) if telemetry and not a.configure_prepare else None
    code = None
    try:
        if a.runner_owned:
            request = load_record(layout, run_id)
            options = layout.path("metadata/prepare_options.tsv")
            with options.open() as f:
                meta = {r["key"]: r["value"] for r in csv.DictReader(f, delimiter="\t")}
            cap = execution_threads(int(meta.get("threads", 1)), root=root)
            if a.threads is not None:
                cap = min(cap, a.threads)
            code = run(
                layout,
                lock,
                request,
                min(cap, len(os.sched_getaffinity(0))),
                integrated=not a.standalone_child,
            )
            return code
        _, g = reads_config(root, opts)
        req = save(
            root,
            opts,
            run_id,
            (g or {}).get("groups", {}),
            fresh=a.fresh == "1",
            standalone=not a.configure_prepare,
        )
        if a.configure_prepare or req is None:
            code = 0
            return code
        code = run_child_group(
            [
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                "--server-dir",
                str(root),
                "--runner-owned",
                "--standalone-child",
                *(["--threads", str(a.threads)] if a.threads else []),
            ],
            environment={**os.environ, **(telemetry.channel() if telemetry else {}), "GPM_REPORT_RUN_ID": run_id},
        )
        return code
    finally:
        try:
            if telemetry:
                telemetry.close_session(session, code)
        finally:
            if not a.runner_owned:
                lock.release()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as e:
        sys.exit("ERROR: telomere refinement: " + str(e))
