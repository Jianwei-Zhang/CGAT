#!/usr/bin/env python3
"""Publish approved terminal additions against one committed LGZ/gap parent."""

import argparse
import csv
import os
from pathlib import Path
import sys
from refinement_config import resolve as reads_config, json_file
from lgz_core.telomere_fallback import load_telomere_sidecar, publish_telomere_fallbacks
from post_lgz_refinement import ParentLock, run_child_group
from refinement_batch import check_seal
from refinement_commit import inventory
from refinement_tools import fingerprint
from run_all_runner import WorkspaceLock, new_run_id
from run_orchestration import sha256_file
from run_resources import execution_threads
from workspace_layout import WorkspaceLayout
from telomere_batch import run, validate_read_binding, check_telomere_publication_presence
from telomere_catalog import current, catalog_rows
from telomere_config import HOME, save, load_record, canonical_tool


def validate_completion(root, run_id):
    """< 5 ms completion check: receipt + current batch + ordered read binding + declared outputs."""
    try:
        layout = WorkspaceLayout.detect(root)
        req = load_record(layout, run_id)
        done = json_file(layout.path(f"{HOME}/completions/{run_id}.json"))
        if done.get("request_sha256") != fingerprint(req) or done.get("exit_code") != 0:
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
        validate_read_binding(layout, req, p)
        check_telomere_publication_presence(layout, p)
        overview = layout.path("06_report/report.html")
        if not overview.is_file() or overview.stat().st_size <= 0:
            raise ValueError("missing telomere overview")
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


def publish_current_fallbacks(layout, request):
    """Only the committed variants of this invocation, never older catalog entries."""
    sealed = load_telomere_sidecar(layout)
    if not sealed or not sealed[0]["candidates"]:
        return
    if not request["selected"]:
        return publish_telomere_fallbacks(layout, dict(batch_id=request["run_id"], tools={}), {})
    state = current(layout)
    done = json_file(layout.path(f"{HOME}/completions/{request['run_id']}.json"))
    if not state or state["batch"] != done["batch"] or done["request_sha256"] != fingerprint(request):
        raise ValueError("unbound telomere completion for provisional resolution")
    if "fallback_ledgers" in state:
        # New transactions have already resolved both families. A second,
        # tip-only publication would detach the ledger from the direct link.
        digest = state["fallback_ledgers"].get("telomere_fallback")
        if not digest:
            return
        ledger = layout.path(f"05_final/telomere_fallback/{state['batch']}/resolution.json")
        if sha256_file(ledger) != digest:
            raise ValueError("changed telomere fallback resolution")
        return json_file(ledger)
    inputs = {}
    for tool, row in state["tools"].items():
        if row["status"] == "published":
            key = f"tel-{state['parent']['parent_id']}-{tool}"
            path = layout.path(f"05_final/details/telomere/{key}/assembly.fa")
            inputs[key] = path, state["publications"][key]
    if not inputs and state.get("exit_code"):
        return  # An entirely failed batch is not a successful LGZ-only publication.
    batch = dict(batch_id=state["batch"], tools=state["tools"])
    return publish_telomere_fallbacks(layout, batch, inputs)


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
        "--" + k: [[v] for v in getattr(a, k)] for k in ("hifi", "ont") if getattr(a, k)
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
            if lock.refinement_fd is not None:
                if request["baseline"] != "lgz" or os.read(lock.refinement_fd, 1) != b"L":
                    raise ValueError("parallel refinement requires a committed LGZ baseline")
            options = layout.path("metadata/prepare_options.tsv")
            with options.open() as f:
                meta = {r["key"]: r["value"] for r in csv.DictReader(f, delimiter="\t")}
            cap = execution_threads(int(meta.get("threads", 1)), root=root)
            if a.threads is not None:
                cap = min(cap, a.threads)
            task_threads = os.environ.get("GPM_TASK_THREADS")
            if isinstance(lock, ParentLock) and task_threads and task_threads.isdecimal() and int(task_threads) >= 1:
                cap = min(cap, int(task_threads))
            available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or cap)
            code = run(
                layout,
                lock,
                request,
                min(cap, available),
                integrated=not a.standalone_child,
            )
            return code
        _, g = reads_config(root, opts)
        # Integrated requests already pin LGZ. Pin standalone auto selection too
        # when there are unresolved Q3 tips, before signing the immutable request.
        if not a.configure_prepare and a.baseline in (None, "auto"):
            sealed = load_telomere_sidecar(layout)
            if sealed and sealed[0]["candidates"]:
                opts["--baseline"] = [["lgz"]]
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
