#!/usr/bin/env python3
"""Prepare once, then run/resume the existing Server execution plan under one lock."""
from __future__ import annotations

try:
    from workspace_layout import workspace_join, WorkspaceLayout, initialize_workspace
except ModuleNotFoundError:
    from .workspace_layout import workspace_join, WorkspaceLayout, initialize_workspace


import json
import os
from concurrent.futures import ThreadPoolExecutor

try:
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    from .runtime_verification import strict_verify
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path

from job_final_catalog import record_early_failure
from run_all_runner import RunnerError, WorkspaceLock, breakpoint_tail, load_plan, new_run_id, run_locked_plan
from run_orchestration import OrchestrationContractError, atomic_write_json, sha256_file
from run_resources import RESOURCE_OPTIONS, update_resources
from long_cigar_recovery.minimap_options import batch_size, seed_fraction
from refinement_config import OPTIONS as GAP_OPTIONS, TYPED_READ_OPTIONS, save_request, ensure_plan, resolve as resolve_refinement, preflight as refinement_preflight

from telomere_config import OPTIONS as TEL_OPTIONS, save_run_requests, ensure_plan as ensure_tel_plan
REFINEMENT_OPTIONS = GAP_OPTIONS | TEL_OPTIONS

ALIASES = {
    "--resume-from": "--from-stage",
    "-b": "--backbone",
    "-gt": "--gapfill-tools", "--gap-tools": "--gapfill-tools",
    "-tt": "--telomere-tools", "--tel-tools": "--telomere-tools",
    "-o": "--out", "--output": "--out", "-t": "--threads",
    "-s": "--score", "-m": "--max-fill",
    "-K": "--minimap-batch", "-f": "--minimap-filter",
    "-sm": "--self-m", "-sn": "--self-n",
    "--lgz-qc-memory-gb": "--grt-qc-memory-gb",
    "--lgz-kmer-size": "--grt-kmer-size",
    "--lgz-execution-profile": "--grt-execution-profile",
    "--lgz-step1-mummer-scope": "--grt-step1-mummer-scope",
    "--lgz-step2-mummer-scope": "--grt-step2-mummer-scope",
}
SINGLE_OPTIONS = {"--from-stage", *TEL_OPTIONS, "--backbone",
    "--out", "--threads", "--score", "--archive-format", "--gapfill-tools",
    "--minimap-preset", "--minimap-batch", "--minimap-filter", "--cen", "--cen-min-len",
    "--cen-min-identity", "--reads", "--reads-type", "--reads-qc", "--grt-qc-memory-gb",
    "--grt-kmer-size", "--max-fill", "--self-m", "--self-n",
    "--grt-execution-profile", "--grt-step1-mummer-scope", "--grt-step2-mummer-scope",
    "--chr-assignment-policy", "--donor-policy", "--donor-scope",
}
PATH_OPTIONS = {"--backbone", "--ref", "--ds", "--reads", "--cen"} | TYPED_READ_OPTIONS
LGZ_PATH_OPTIONS = PATH_OPTIONS - TYPED_READ_OPTIONS


def parse_options(argv: list[str], cwd: Path) -> dict[str, list[list[str]]]:
    options: dict[str, list[list[str]]] = {}
    index = 0
    while index < len(argv):
        key = ALIASES.get(argv[index], argv[index])
        count = 0 if key in {"--skip-self", "--skip-upstream-checks", "--strict-verify"} else 2 if key == "--tel" else 1
        if key in TYPED_READ_OPTIONS:
            count = 0
            while index + count + 1 < len(argv) and not argv[index + count + 1].startswith("-"):
                count += 1
            if not count:
                raise RunnerError(f"{key} requires at least one reads file")
        elif key in {"--ref", "--ds"}:
            if index + 2 < len(argv) and not argv[index + 2].startswith("-"):
                count = 2
        elif key not in SINGLE_OPTIONS and key not in {"--skip-self", "--skip-upstream-checks", "--strict-verify", "--tel"}:
            raise RunnerError(f"Unknown argument: {key}")
        values = argv[index + 1:index + count + 1]
        if len(values) != count or any(value.startswith("--") for value in values):
            raise RunnerError(f"{key} requires a value; see run.sh --help")
        if key == "--backbone" and (key in options or values[0].startswith("-")):
            raise RunnerError("--backbone requires exactly one FASTA and may occur only once")
        if key in TYPED_READ_OPTIONS:
            values = [os.path.abspath(cwd / value) for value in values]
        elif key in PATH_OPTIONS or key == "--out":
            values[-1] = str((cwd / values[-1]).resolve())
        if key in ({"--max-fill", "--self-m", "--self-n", *RESOURCE_OPTIONS} - {"--minimap-batch"}) and not re.fullmatch(r"[1-9][0-9]*", values[0]):
            raise RunnerError(f"{key} must be a positive integer")
        if key in {"--minimap-batch", "--minimap-filter"}:
            try:
                values[0] = (batch_size if key == "--minimap-batch" else seed_fraction)(values[0])
            except ValueError as exc:
                raise RunnerError(str(exc)) from exc
        allowed = {"--reads-type": {"hifi", "ont"}, "--grt-execution-profile": {"baseline", "optimized"},
                   "--grt-step1-mummer-scope": {"full", "gap-screen"},
                   "--grt-step2-mummer-scope": {"full", "gap-screen"},
                   "--chr-assignment-policy": {"v1", "v2"},
                   "--donor-policy": {"v1", "v2", "donor_assignment_policy_v1", "donor_locus_policy_v2"},
                   "--donor-scope": {"pool", "global", "safe_donor_pool_v2"}}
        if key in allowed and values[0] not in allowed[key]:
            raise RunnerError(f"Invalid {key}: {values[0]}")
        if key in TYPED_READ_OPTIONS:
            # Canonicalize grouped and repeated flags identically for resume.
            options.setdefault(key, []).extend([value] for value in values)
        elif key in {"--ds", "--reads", "--tel"}:
            options.setdefault(key, []).append(values)
        else:
            options[key] = [values]
        index += count + 1
    return options


def input_identities(options: dict) -> dict:
    identities = {}
    for key in LGZ_PATH_OPTIONS:
        for values in options.get(key, []):
            path = Path(values[-1])
            stat = path.stat()
            identities[str(path)] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    return identities


def _science_hash_workers(options: dict) -> int:
    raw = options.get("--threads", [[None]])[-1][0]
    try:
        budget = int(raw) if raw is not None else (os.cpu_count() or 1)
    except (TypeError, ValueError):
        budget = 1
    return min(max(1, budget), 8)


def _hash_science_inputs(options: dict, *, keys=("--backbone", "--ds", "--ref"), max_workers: int | None = None) -> dict[str, str]:
    unique_paths = list(dict.fromkeys(
        group[-1] for key in keys for group in options.get(key, [])
    ))
    if not unique_paths:
        return {}
    workers = _science_hash_workers(options) if max_workers is None else max(1, int(max_workers))
    if workers <= 1 or len(unique_paths) <= 1:
        return {path: sha256_file(Path(path)) for path in unique_paths}
    with ThreadPoolExecutor(max_workers=min(workers, len(unique_paths))) as executor:
        futures = [(path, executor.submit(sha256_file, Path(path))) for path in unique_paths]
        return {path: future.result() for path, future in futures}


def check_resume_options(requested: dict, saved: dict, identities: dict, *, breakpoint=False) -> None:
    for key, value in requested.items():
        if key in {"--out", "--max-fill", *RESOURCE_OPTIONS, *REFINEMENT_OPTIONS}:
            continue
        prepared = saved.get(key)
        if value != prepared:
            raise RunnerError(f"{key} differs from the prepared workspace. Use a new -o directory for changed inputs/settings.")
    if breakpoint:
        return  # Paths/options still match; the original inputs are not prerequisites here.
    for path, identity in input_identities({k: v for k, v in requested.items() if k in LGZ_PATH_OPTIONS}).items():
        if identities.get(path) != identity:
            raise RunnerError(f"Input changed since preparation: {path}. Use a new -o directory.")


def update_fill_limit(root: Path, limit: str) -> None:
    script, runtime_name = next(
        ((workspace_join(root, filename), module) for filename, module in (
            ("run_lgz_step2.sh", "lgz_step2.py"),
            ("run_grt_step2.sh", "grt_step2.py"),
            ("run_grt_step12.sh", "grt_step12.py"),
        ) if (workspace_join(root, filename)).is_file()),
        (workspace_join(root, "run_lgz_step2.sh"), "lgz_step2.py"),
    )
    if workspace_join(root, "metadata/backbone_entry.json").is_file():
        from backbone_entry import entry
        if entry(root)["entry_mode"] == "C": raise RunnerError("--max-fill requires donor LGZ")
        runtime_name = "backbone_repair.py"
    runtime = workspace_join(root, ".prepare_lib/tools", runtime_name)
    if not script.is_file() or not runtime.is_file():
        raise RunnerError("This workspace has no staged LGZ Step2 runtime; update its Server runtime before changing the limit.")
    # A legacy script can call the compatibility facade after a code-only update.
    candidates = [runtime]
    if runtime_name == "grt_step2.py":
        candidates.append(runtime.with_name("lgz_step2.py"))
    if not any(path.is_file() and "--max-fill" in path.read_text(encoding="utf-8") for path in candidates):
        raise RunnerError("This workspace runtime predates --max-fill; update its Server runtime before changing the limit.")
    lines = script.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("python3 "):
            continue
        words = shlex.split(line)
        if not any(Path(word).name == runtime_name for word in words):
            continue
        if "--max-fill" in words:
            position = words.index("--max-fill") + 1
            if words[position] == limit:
                return
            words[position] = limit
        else:
            words += ["--max-fill", limit]
        lines[index] = shlex.join(words)
        temporary = script.with_suffix(".sh.tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.chmod(script.stat().st_mode)
        os.replace(temporary, script)
        # An explicit science change is not a size-only resume. Invalidate the
        # outer fast receipts; native units still choose their own lawful reuse.
        from run_outer_checkpoints import OuterCheckpointManager
        manager = OuterCheckpointManager(root)
        for unit in ("grt_step12", "grt_step2", "grt_step3", "finalize_evidence"):
            manager.checkpoint_path(unit).unlink(missing_ok=True)
        return
    raise RunnerError(f"Cannot locate Step2 command in {script}")


def prepare_workspace(script: Path, argv: list[str], root: Path) -> int:
    # Forward scheduler cancellation to preparation as well as the compute stages.
    log_path = workspace_join(root, "logs/prepare.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[PREPARE] workspace={root} log={log_path}", flush=True)
    log = log_path.open("a", encoding="utf-8")
    owner = json.loads((workspace_join(root, ".run_all/lock/owner.json")).read_text())
    environment = {**os.environ, "GPM_SERVER_PREPARE_RUN_ID": owner["run_id"]}
    launch = json.loads(workspace_join(root, ".run_all/launch.json").read_text())
    environment["GPM_REPLAY_REFERENCE_ONLY_FILTER"] = "0" if launch.get("minimap_filter_scope") == "project" else "1"
    child = subprocess.Popen(["bash", str(script), *argv], start_new_session=True,
                             env=environment, stdout=log, stderr=subprocess.STDOUT)
    received = []
    def forward(number, _frame):
        received.append(number)
        try:
            os.killpg(child.pid, number)
        except ProcessLookupError:
            pass
    previous = {number: signal.signal(number, forward) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        result = child.wait()
        if result and log_path.exists():
            print("".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)[-30:]), file=sys.stderr)
        return 128 + received[0] if received else (128 - result if result < 0 else result)
    finally:
        log.close()
        for number, handler in previous.items():
            signal.signal(number, handler)


def execute(argv: list[str], server_source: Path) -> int:
    # The in-process launcher is also used by integrations: do not leak CLI
    # strict mode into their next independent run.
    prior = os.environ.get("CGAT_STRICT_VERIFY")
    try:
        return _execute(argv, server_source)
    finally:
        if prior is None:
            os.environ.pop("CGAT_STRICT_VERIFY", None)
        else:
            os.environ["CGAT_STRICT_VERIFY"] = prior


def _execute(argv: list[str], server_source: Path) -> int:
    if "--help" in argv or "-h" in argv:
        result = subprocess.run(["bash", str(server_source / "prepare.sh"), "--help"], capture_output=True, text=True)
        print(result.stdout.replace("server/prepare.sh", "server/run.sh"))
        print("run.sh prepares once and automatically executes the full workflow.\n"
              "Resume: rerun the same command, or bash server/run.sh -o <workspace>.\n"
              "Direct breakpoint: --from-stage <unit or alias> (also --resume-from); --skip-upstream-checks is the default.\n"
              "Deep verification: --strict-verify or CGAT_STRICT_VERIFY=1.\n"
              "Resume with a new thread budget: bash server/run.sh -o <workspace> --threads 64\n"
              "Change only the Step2 refill limit: bash server/run.sh -o <workspace> --max-fill 2000000\n"
              "Append refinement: bash server/run.sh -o <workspace> --hifi reads.fq.gz [--ont ont.fq.gz]\n"
              "Select stages: --gap-tools / -gt and --tel-tools / -tt; both default to degap with reads; each takes all, none, or CSV")
        return result.returncode
    options = parse_options(argv, Path.cwd())
    if options.pop("--strict-verify", None):
        os.environ["CGAT_STRICT_VERIFY"] = "1"
    options.pop("--skip-upstream-checks", None)
    from_stage = options.pop("--from-stage", [[None]])[-1][0]
    root = Path(options.get("--out", [[str(Path.cwd() / "gpm_server")]])[-1][0])
    fresh = not root.exists() or not any(root.iterdir())
    if fresh and from_stage:
        raise RunnerError("--from-stage requires an already prepared workspace")
    if fresh:
        if "--backbone" in options:
            from backbone_entry import fresh as validate_entry
            validate_entry(options)
            # Validate typed reads even when downstream tools are explicitly disabled.
            for key in TYPED_READ_OPTIONS:
                for group in options.get(key, []):
                    if not Path(group[0]).is_file() or not os.access(group[0],os.R_OK):
                        raise RunnerError(f"Unreadable typed read input: {group[0]}")
        elif "--ref" not in options or "--ds" not in options:
            raise RunnerError("A new workspace requires --ref and --ds; see run.sh --help")
        initialize_workspace(root, prepared_runtime=".lib", job_outputs=True, project_delivery=True)
    manifest_path = workspace_join(root, ".run_all/launch.json")
    run_id = new_run_id()
    lock = WorkspaceLock(root, run_id)
    try:
        import resource_telemetry as telemetry
    except ImportError:
        telemetry = None
    session = code = None
    try:
        lock.acquire()
        if telemetry:
            session = telemetry.open_session(root, run_id, "full", fresh=fresh, threads=options.get("--threads", [[None]])[-1][0])
        saved = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
        ready = saved.get("prepared", False) if saved else (workspace_join(root, "run_all.sh")).is_file()
        if from_stage and not ready:
            raise RunnerError("--from-stage requires an already prepared workspace")
        tail = breakpoint_tail(root, from_stage)
        needs_requests = tail is None or bool({"refinement", "telomere_refinement"} & tail)
        if not needs_requests and REFINEMENT_OPTIONS.intersection(options):
            raise RunnerError("refinement options cannot change stages before the breakpoint")
        if tail is not None and "--max-fill" in options and not {"grt_step2", "grt_step12"} & tail:
            raise RunnerError("--max-fill cannot change Step2 before the breakpoint")
        if saved:
            check_resume_options(options, saved["options"], saved["inputs"], breakpoint=bool(from_stage))
            if "--backbone" in saved["options"]:
                if strict_verify() and not from_stage:
                    saved_hashes = saved.get("science_sha256")
                    checked = [
                        (key, group[-1])
                        for key in ("--backbone", "--ds", "--ref")
                        for group in options.get(key, [])
                    ]
                    if checked:
                        if not isinstance(saved_hashes, dict):
                            raise RunnerError(f"{checked[0][0]} missing science_sha256 receipt; use a new -o workspace")
                        for key, path in checked:
                            if path not in saved_hashes:
                                raise RunnerError(f"{key} missing science_sha256 receipt; use a new -o workspace")
                        current_hashes = _hash_science_inputs(options)
                        for key, path in checked:
                            if current_hashes[path] != saved_hashes[path]:
                                raise RunnerError(f"{key} content changed; use a new -o workspace")
                if ready:
                    from backbone_entry import verify, entry
                    if strict_verify() and not from_stage:
                        verify(root)
                    if "--max-fill" in options and entry(root)["entry_mode"] == "C":
                        raise RunnerError("--max-fill requires donor LGZ")
        elif ready and any(key not in {"--out", "--max-fill", *RESOURCE_OPTIONS, *REFINEMENT_OPTIONS} for key in options):
            raise RunnerError("Resume this existing workspace with run.sh -o <workspace>; its original launch settings were not recorded by run.sh.")
        if tail is None:
            _, refinement_request = resolve_refinement(root, options, saved_reads=saved["options"] if saved else None)
            refinement_preflight(refinement_request, runtime=False)
        # Persist downstream settings before preparation/handoff so an interrupted
        # first launch can resume with only -o, without losing its supplied reads.
        if needs_requests:
            save_run_requests(root, options, run_id, fresh=fresh, saved_reads=saved["options"] if saved else None)
        from migrated_lgz import verified_baseline
        frozen = verified_baseline(root, fast=bool(from_stage) or not strict_verify()) if ready else None
        if frozen is not None and "--max-fill" in options:
            raise RunnerError("Migrated LGZ is frozen under its original engine; use a new workspace to change LGZ science.")
        if strict_verify() and not from_stage and ready and frozen is None and any(unit.unit_id.startswith("ref:") for unit in load_plan(root)):
            sys.path.insert(0, str(server_source / "tools/long_cigar_recovery"))
            from resume_reference import handoff
            from run_outer_checkpoints import OuterCheckpointManager
            handoff_report = handoff(root, server_source, run_id, load_plan(root), OuterCheckpointManager(root))
            print("[REFERENCE HANDOFF] " + json.dumps(handoff_report, ensure_ascii=True), flush=True)
        if not ready:
            if saved is None and "--backbone" not in options and ("--ref" not in options or "--ds" not in options):
                raise RunnerError("A new workspace requires --ref and --ds; see run.sh --help")
            if saved is None:
                if any(path.name != (".runtime" if WorkspaceLayout.detect(root).version == 2 else ".run_all") for path in root.iterdir()):
                    raise RunnerError(f"Output directory is not an empty or prepared Server workspace: {root}")
                # Store absolute input paths so preparation can also resume from another cwd.
                options.setdefault("--minimap-filter", [["0.005"]])
                absolute_argv = [item for key, groups in options.items() if (key not in REFINEMENT_OPTIONS or "--backbone" in options) for values in groups for item in [key, *values]]
                if "--out" not in options:
                    absolute_argv += ["--out", str(root)]
                saved = {"schema_version": 1, "minimap_filter_scope": "project", "prepared": False, "argv": absolute_argv,
                         "options": {key: value for key, value in options.items() if key not in REFINEMENT_OPTIONS}, "inputs": input_identities(options)}
                if "--backbone" in options:
                    # Kept populated for non-strict launches because backbone_entry.py:103
                    # and user_backbone_prepare.py:139 unconditionally verify launch.json's
                    # science_sha256; hash unique inputs concurrently to cut wall time.
                    saved["science_sha256"] = _hash_science_inputs(options)
                atomic_write_json(manifest_path, saved)
            prepare_argv = saved["argv"]
            # Replay an interrupted launch without its retired scheduling hint.
            # New commands still reject this flag; preserve the original receipt.
            if "--reference-schedule" in prepare_argv:
                i = prepare_argv.index("--reference-schedule")
                if prepare_argv[i + 1:i + 2] not in (["shared"], ["exclusive"]):
                    raise RunnerError("Invalid saved reference schedule")
                prepare_argv = prepare_argv[:i] + prepare_argv[i + 2:]
            phase = telemetry.begin("prepare") if telemetry else None
            status = None
            try:
                status = prepare_workspace(server_source / "prepare.sh", prepare_argv, root)
            finally:
                if telemetry:
                    telemetry.end(phase, "success" if status == 0 else "failed", "computed")
            if status:
                code = record_early_failure(root, lock, run_id, status)
                return code
            load_plan(root)
            saved["prepared"] = True
            atomic_write_json(manifest_path, saved)
        update_resources(root, options, run_id)
        if "--max-fill" in options:
            limit = options["--max-fill"][-1][0]
            update_fill_limit(root, limit)
            if saved:
                saved["effective_max_fill"] = int(limit)
                atomic_write_json(manifest_path, saved)
        if needs_requests:
            save_request(root, options, run_id, saved_reads=saved["options"] if saved else None)
        if not from_stage or REFINEMENT_OPTIONS.intersection(options):
            ensure_plan(root)
            ensure_tel_plan(root)
        units = load_plan(root, from_stage)
        code = run_locked_plan(root, units, lock, from_stage=from_stage)
        return code
    finally:
        try:
            if telemetry:
                telemetry.close_session(session, code)
            if telemetry and session and code == 0:
                try:
                    from regenerate_reports import refresh_in_place
                    layout = WorkspaceLayout.detect(root)
                    if layout.version == 2:
                        refresh_in_place(layout, lock)
                except Exception:
                    pass
        finally:
            lock.release()


def main() -> int:
    try:
        return execute(sys.argv[1:], Path(__file__).resolve().parents[1])
    except (OSError, ValueError, KeyError, RunnerError, OrchestrationContractError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
