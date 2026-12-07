"""Process-supervised, failure-isolated staging for one post-LGZ refinement batch.

The caller must hold the workspace lock and validate the LGZ completion receipt.
The batch does not publish private staging or pretend that App delivery is done.
It returns verified staged results so a separate publication transaction can
commit successful branches even when another native tool fails.
"""
from __future__ import annotations

from contextlib import ExitStack
import csv
import hashlib
import io
import json
from pathlib import Path
import os
import re
import signal
import subprocess
import tempfile
import time
import sys
import uuid

try:
    from workspace_layout import automatic_dir, WorkspaceLayout, TOOL_DIRECTORIES, workspace_join
    from post_lgz_degap import atomic_json, digest
    from refinement_tools import ToolError, fingerprint
    from refinement_recipes import select_tools, select_reads, broker_control
    from refinement_native import stage_refinement
    from refinement_cache import find_completed
    from refinement_presets import sync_workspace
    from refinement_reports import build_tool_report, build_failure_report
    from refinement_overview import render_overview
    from refinement_source_evidence import build as build_source_evidence
    from refinement_source_marks import annotation_inputs
    from degap_manual_catalog import content_digest
except ModuleNotFoundError:
    from .workspace_layout import automatic_dir, WorkspaceLayout, TOOL_DIRECTORIES, workspace_join
    from .post_lgz_degap import atomic_json, digest
    from .refinement_tools import ToolError, fingerprint
    from .refinement_recipes import select_tools, select_reads, broker_control
    from .refinement_native import stage_refinement
    from .refinement_cache import find_completed
    from .refinement_presets import sync_workspace
    from .refinement_reports import build_tool_report, build_failure_report
    from .refinement_overview import render_overview
    from .refinement_source_evidence import build as build_source_evidence
    from .refinement_source_marks import annotation_inputs
    from .degap_manual_catalog import content_digest


try:
    import resource_telemetry as telemetry
except ImportError:  # an older prepared runtime has no observer
    telemetry = None


def baseline_seal(root):
    final_path = workspace_join(root, "metadata/grt_final_path.json")
    final_bytes = final_path.read_bytes()
    payload = json.loads(final_bytes)
    locator = workspace_join(root, "metadata/source_seq_locator.tsv")
    locator_bytes = locator.read_bytes()
    paths = {workspace_join(root, payload["q4_relpath"])}
    for row in csv.DictReader(io.StringIO(locator_bytes.decode("utf-8")), delimiter="\t"):
        paths.add(workspace_join(root, row["fasta_relpath"]))
    reference = workspace_join(root, "metadata/reference.tsv")
    if reference.is_file():
        with reference.open(newline="", encoding="utf-8") as stream:
            references = list(csv.DictReader(stream, delimiter="\t"))
        if len(references) != 1:
            raise ToolError("shared refinement reference catalog is ambiguous")
        paths.update((reference, workspace_join(root, references[0]["fasta_relpath"])))
    for name in ("metadata/prepare_options.tsv", "metadata/annotation_library_snapshot.json", "tel/rules.tsv", "cen/reference.tsv", "cen/library.fa"):
        path = workspace_join(root, name)
        if path.exists() or path.is_symlink():
            paths.add(path)
    paths.update(row["path"] for row in annotation_inputs(root, [row["chr"] for row in payload.get("chromosomes", [])]))
    if payload.get("backbone_mode") == "user_supplied":
        paths.update(workspace_join(root, name) for name in ("metadata/backbone_entry.json", "metadata/backbone_comparison.json", "metadata/grt_q0_freeze.json"))
    sealed = {str(path): content_digest(path) for path in sorted(paths)}
    sealed.update({str(final_path): hashlib.sha256(final_bytes).hexdigest(), str(locator): hashlib.sha256(locator_bytes).hexdigest()})
    check_seal(sealed)
    return sealed


def check_seal(seal):
    for path, expected in seal.items():
        if content_digest(Path(path)) != expected:
            raise ToolError(f"shared refinement input changed: {path}")


def read_bindings(recipe):
    rows = recipe.get("reads", [])
    if not isinstance(rows, list):
        raise ToolError("refinement recipe has an invalid reads binding")
    result = {}
    for row in rows:
        if row.get("not_consumed"):
            continue
        path, sha = row.get("path"), row.get("sha256")
        if not isinstance(path, str) or not Path(path).is_absolute() or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ToolError("refinement recipe lacks a content-bound reads identity")
        if path in result and result[path] != sha:
            raise ToolError("refinement recipe has contradictory reads identities")
        result[path] = sha
    return result


def parallel_width(threads, count, explicit):
    value = explicit if explicit is not None else os.environ.get("CGAT_REFINE_PARALLEL_TOOLS", "1")
    if value == "auto":
        value = 1
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ToolError("max_parallel_tools must be positive")
    return min(int(value), threads, count)


def _cancel_scope(env):
    if env.get("CGAT_RESOURCE_BROKER"):
        try:
            broker_control(env, "cancel")
        except (OSError, ValueError) as error:
            # Never let a lost broker skip local process-group cleanup.
            print(f"[REFINEMENT] broker cancellation unavailable: {type(error).__name__}", file=sys.stderr)


def _broker_overlay(stack, threads):
    if os.environ.get("CGAT_RESOURCE_BROKER"):
        if not os.environ.get("CGAT_RESOURCE_TOKEN"):
            raise ToolError("configured resource broker lacks capability")
        return lambda scope: {"CGAT_RESOURCE_SCOPE": scope}
    try:
        from dynamic_resources import ResourceLedger
        from resource_broker import ResourceBroker
    except ImportError:
        return lambda scope: {}
    directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="cgat-broker-"))
    broker = stack.enter_context(ResourceBroker(ResourceLedger(threads), runtime_dir=Path(directory)))
    return broker.env_overlay


def _worker_command():
    return [sys.executable, "-B", str(Path(__file__).resolve())]


def _worker(task):
    root, tool, threads = Path(task["root"]), task["tool"], task["threads"]
    if task["family"] == "gap":
        return stage_refinement(root, tool, task["groups"], threads, run_id=task["attempt"])
    if task["family"] == "tel":
        from telomere_batch import native_worker
        return native_worker(task)
    raise ToolError("unknown native worker family")


def _kill_group(child, sig):
    try:
        os.killpg(child.pid, sig)
    except ProcessLookupError:
        pass


def supervise(root, tools, threads, width, prepare, finish, verify, *, family, batch, parent_variant=None):
    """Prepare in the lock owner. Exec only misses; reap before releasing workspace ownership.

    prepare returns (worker request, None) or (None, cached result). finish observes
    actual completion order; the caller folds its saved outcomes in request order.
    """
    parent_id = telemetry.parent_attempt() if telemetry else None
    pending = iter(tools)
    live = {}
    stopped = None

    def stop(number, _frame):
        nonlocal stopped
        stopped = number

    def complete(tool, phase, result=None, error=None, reused=False):
        try:
            verify()  # includes failures, before recording a recoverable native success
        except (OSError, ValueError):
            if telemetry:
                telemetry.end(phase, "failed")
            raise
        if telemetry:
            execution = (result or {}).get("provenance", {}).get("execution", {}) if family == "gap" else {}
            telemetry.outcome(phase, dict(status="failed" if error else "staged",
                                          native_reused=execution.get("native_reused", False),
                                          native_origin=execution.get("native_origin"),
                                          reused_from=result["run_id"] if reused else None),
                              result if family == "gap" else None)
        finish(tool, result, error, reused)

    with ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="attempts-", dir=root)))
        overlay = None
        exhausted = False
        try:
            while True:
                if stopped:
                    from post_lgz_refinement import Terminated
                    raise Terminated(stopped)
                if not live and exhausted:
                    break
                if len(live) < width and not exhausted:
                    tool = next(pending, None)
                    if tool is None:
                        exhausted = True
                        continue
                    verify()
                    attempt = uuid.uuid4().hex
                    unit = family + "." + ("telseeker" if family == "tel" and tool == "degap" else tool)
                    phase = (telemetry.begin(unit, batch=batch, tool_attempt=attempt, parent_variant=parent_variant,
                                             attempt_id=attempt, parent_id=parent_id) if telemetry else None)
                    try:
                        task, cached = prepare(tool, attempt)
                        if task is not None:
                            if stopped:
                                from post_lgz_refinement import Terminated
                                raise Terminated(stopped)
                            if overlay is None:
                                overlay = _broker_overlay(stack, threads)
                            cwd = tmp / attempt
                            cwd.mkdir(mode=0o700)
                            env = {**os.environ, **overlay(unit + ":" + attempt), "TMPDIR": str(cwd)}
                            env.pop("CGAT_TELEMETRY_CHANNEL", None)
                            slots = threads // width
                            if env.get("CGAT_RESOURCE_BROKER"):
                                status = broker_control(env, "status")
                                # The status pressure flag may include an as-yet unsampled
                                # ledger. Native requests, not this liveness check, admit work.
                                if status["total_cpu"] < width:
                                    raise ToolError("resource broker cannot admit requested parallel width")
                                slots = min(slots, status["total_cpu"] // width)
                            task.update(tool=tool, attempt=attempt, threads=slots, family=family)
                            (cwd / "request.json").write_text(json.dumps(task))
                            child = subprocess.Popen(_worker_command(), cwd=cwd, env=env, start_new_session=True)
                            live[tool] = child, phase, cwd, env
                    except KeyboardInterrupt:
                        if telemetry:
                            telemetry.end(phase, "interrupted")
                        raise
                    except Exception as error:
                        complete(tool, phase, error=error)
                    else:
                        if task is None:
                            complete(tool, phase, cached, reused=True)
                    continue
                for tool, (child, phase, cwd, env) in list(live.items()):
                    # Keep the leader waitable until after signalling its descendants;
                    # reaping it first allows the numeric PGID to be recycled.
                    if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                        continue
                    _kill_group(child, signal.SIGKILL)
                    code = child.wait()
                    del live[tool]
                    try:
                        if code:
                            _cancel_scope(env)
                            raise ToolError(f"{tool} worker exited with status {code}")
                        reply = json.loads((cwd / "result.json").read_text())
                        if "error" in reply:
                            raise ToolError(reply["error"])
                        result = reply["result"]
                        if family == "gap" and (result["tool"] != tool or result["run_id"] != cwd.name):
                            raise ToolError("worker result belongs to another attempt")
                    except Exception as error:
                        complete(tool, phase, error=error)
                    else:
                        complete(tool, phase, result)
                if live:
                    time.sleep(0.02)
        finally:
            for child, _, _, _ in live.values():
                _kill_group(child, signal.SIGTERM)
            for _, _, _, env in live.values():
                _cancel_scope(env)
            if live:
                time.sleep(0.1)
            for child, phase, _, _ in live.values():
                _kill_group(child, signal.SIGKILL)
                child.wait()
                if telemetry:
                    telemetry.end(phase, "interrupted")


class InputChanged(ToolError):
    pass


def execute_batch(root, groups, threads, *, tools=None, batch_id=None, max_parallel_tools=None):
    root = Path(root).resolve()
    if WorkspaceLayout.detect(root).version != 2:
        raise ToolError("refinement batch requires explicit migration to the numbered workspace")
    selected = select_tools(tools, has_reads=any(groups.values()))
    if type(threads) is not int or threads < 1:
        raise ToolError("refinement threads must be positive")
    batch_id = batch_id or uuid.uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", batch_id):
        raise ToolError("invalid refinement batch identity")
    target = root / ".runtime/refinement/batches" / (batch_id + ".json")
    if target.exists() or target.is_symlink():
        raise ToolError("refinement batch already exists; resume requires content validation")
    if telemetry:
        for unit in telemetry.GAP:
            if unit[4:] not in selected:
                telemetry.end(telemetry.begin(unit, batch=batch_id), "not_requested", "not_run")
    # No tools selected does not fabricate a refined result or require new reads.
    if not selected:
        batch = {"schema": "cgat.refinement-batch", "schema_version": 1, "batch_id": batch_id,
                 "status": "not_requested", "tools": {}, "exit_code": 0}
        atomic_json(target, batch)
        return {"batch": batch, "staged_results": {}, "exit_code": 0}
    for tool in selected:
        select_reads(tool, groups)
    layout = WorkspaceLayout.detect(root)
    final = json.loads(layout.path('metadata/grt_final_path.json').read_text())
    with layout.path(final['q4_relpath']).open('rb') as fasta:
        # LGZ has already validated this FASTA. Headers are not sequence.
        if final.get('backbone_mode') == 'user_supplied':
            from backbone_refinement import has_gap as has_structural_gap
            has_gap = has_structural_gap(fasta)
        else:
            has_gap = any(not line.startswith(b'>') and (b'N' in line or b'n' in line) for line in fasta)
    if not has_gap:
        if telemetry:
            for tool in selected:
                telemetry.end(telemetry.begin("gap." + tool, batch=batch_id), "skipped", "not_run")
        print('[REFINEMENT] 0 gaps in LGZ baseline; skipping all requested tools', flush=True)
        batch = {'schema': 'cgat.refinement-batch', 'schema_version': 1, 'batch_id': batch_id,
                 'status': 'no_remaining_gaps', 'gap_count': 0, 'exit_code': 0,
                 'tools': {tool: {'status': 'no_remaining_gaps', 'native_executed': False} for tool in selected}}
        atomic_json(target, batch)
        return {'batch': batch, 'staged_results': {}, 'exit_code': 0}
    width = parallel_width(threads, len(selected), max_parallel_tools)
    sealed = baseline_seal(root)
    shared_reads, staged = {}, {}
    batch = {"schema": "cgat.refinement-batch", "schema_version": 1, "batch_id": batch_id,
             "status": "running", "baseline_inputs": sealed, "threads": threads,
             "tools": {tool: {"status": "pending"} for tool in selected}, "exit_code": None}
    atomic_json(target, batch)
    invalidated = False
    outcomes = {}

    def verify():
        try:
            check_seal(sealed)
            check_seal(shared_reads)
        except (ValueError, OSError) as error:
            raise InputChanged(str(error)) from error

    def prepare(tool, attempt):
        batch["tools"][tool].update(status="running", run_id=attempt, phase="native")
        atomic_json(target, batch)
        if tool == "degap":
            sync_workspace(root)
        cached = find_completed(root, tool, groups)
        return (None, cached) if cached is not None else (dict(root=str(root), groups=groups), None)

    def finish(tool, result, error, reused):
        record = batch["tools"][tool]
        outcomes[tool] = result, error, reused
        # Persist completed private staging even if a sibling is subsequently cancelled.
        if result is not None:
            record.update(status="staged", final_staging=result["staging"])
            if reused:
                record["reused_from"] = result["run_id"]
        if error is not None:
            record.update(status="failed", error=str(error))
        atomic_json(target, batch)

    try:
        if width > 1:
            try:
                # Include a failed worker which dies before writing its recipe.
                for tool in selected:
                    for paths in select_reads(tool, groups)["selected"].values():
                        for path in paths:
                            name = str(Path(path).resolve(strict=True))
                            if name not in shared_reads:
                                shared_reads[name] = content_digest(Path(name))
                supervise(target.parent, selected, threads, width, prepare, finish, verify,
                          family="gap", batch=batch_id)
            except (InputChanged, OSError) as error:
                invalidated = True
                batch["invalidation_error"] = str(error)
        for tool in (() if invalidated else selected):
            record = batch["tools"][tool]
            try:
                check_seal(sealed)
                check_seal(shared_reads)
            except (OSError, ValueError) as error:
                invalidated = True
                record.update(status="invalidated", error=str(error))
                break
            attempt = record.get("run_id") or uuid.uuid4().hex
            record.update(status="running", run_id=attempt, phase="native")
            atomic_json(target, batch)
            phase = telemetry.begin("gap." + tool, batch=batch_id, tool_attempt=attempt) if telemetry and width == 1 else None
            result = None
            try:
                try:
                    if width > 1:
                        result, error, reused = outcomes[tool]
                        if error is not None:
                            raise error
                    else:
                        if tool == "degap":
                            sync_workspace(root)
                        result = find_completed(root, tool, groups)
                        reused = result is not None
                        if not reused:
                            result = stage_refinement(root, tool, groups, threads, run_id=attempt)
                    if not reused and final.get("backbone_mode") == "user_supplied":
                        from backbone_refinement import admit
                        admit(root, result)
                    if reused:
                        record["reused_from"] = result["run_id"]
                        record["requested_reads"] = select_reads(tool, groups)
                    record.update(status="staged", run_id=result["run_id"], final_staging=result["staging"])
                    staged[tool] = result
                    execution = result.get("provenance", {}).get("execution", {})
                    record.update(phase="source_evidence", native_status="staged", native_reused=execution.get("native_reused", False),
                                  native_origin=execution.get("native_origin"))
                    atomic_json(target, batch)
                    result["source_evidence"] = build_source_evidence(root, result, threads)
                    record["source_evidence"] = result["source_evidence"]
                    record["phase"] = "report"
                    record["report"] = build_tool_report(root, result)
                    record["phase"] = "staged"
                except Exception as error:
                    record.update(status="failed", error_type=type(error).__name__, error=str(error))
                    if record["phase"] == "native":
                        marker = automatic_dir(root, tool) / "02_jobs" / record["run_id"] / "invocation.json"
                        try:
                            if marker.is_symlink():
                                raise ValueError("invalid invocation marker")
                            state = json.loads(marker.read_text())
                            if state.get("native_status") == "success" and state.get("phase") == "admission":
                                record.update(phase="admission", native_status="success", native_reused=state.get("native_reused", False),
                                              native_origin=state.get("native_origin"))
                        except (OSError, ValueError, TypeError):
                            pass
                    try:
                        record["report"] = build_failure_report(root, tool, record["run_id"], error, phase=record["phase"])
                    except Exception as report_error:
                        record["report_error"] = str(report_error)
                recipe_path = automatic_dir(root, tool) / "01_inputs" / attempt / "recipe.json"
                try:
                    # Failed native attempts still attest which reads were actually
                    # used. Their failure must not make later tools switch input bytes.
                    if result is not None:
                        recipe = result["provenance"]["execution"]["recipe"]
                    else:
                        recipe = json.loads(recipe_path.read_text()) if recipe_path.is_file() else {"reads": []}
                    for path, sha in read_bindings(recipe).items():
                        if path in shared_reads and shared_reads[path] != sha:
                            raise ToolError("tools consumed different bytes for the same selected reads input")
                        shared_reads[path] = sha
                    check_seal(sealed)
                    check_seal(shared_reads)
                except (OSError, ValueError, KeyError) as error:
                    invalidated = True
                    record.update(status="invalidated", error=str(error))
                    break
            finally:
                if telemetry and width == 1:
                    if sys.exc_info()[0]:
                        telemetry.end(phase, "interrupted" if isinstance(sys.exc_info()[1], KeyboardInterrupt) else "failed")
                    else:
                        telemetry.outcome(phase, record, result)
            atomic_json(target, batch)
        if invalidated:
            for record in batch["tools"].values():
                if record["status"] in {"pending", "running", "staged"}:
                    record["status"] = "invalidated"
            staged.clear()
            batch.update(status="invalidated", exit_code=1)
        else:
            failed = any(record["status"] == "failed" for record in batch["tools"].values())
            ready = any(record["status"] == "staged" for record in batch["tools"].values())
            batch.update(status="partial_failure" if failed and ready else "failed" if failed else "staged", exit_code=int(failed))
        batch["reads_inputs"] = shared_reads
        try:
            batch["overview"] = render_overview(root, batch, staged)
        except Exception as error:
            batch["overview_error"] = {"type": type(error).__name__, "message": str(error)}
            if batch["exit_code"] == 0:
                batch["status"] = "report_failed"
            batch["exit_code"] = 1
        atomic_json(target, batch)
        return {"batch": batch, "staged_results": staged, "exit_code": batch["exit_code"]}
    except BaseException as error:
        for record in batch["tools"].values():
            if record["status"] == "running":
                record["status"] = "interrupted"
            elif record["status"] == "pending":
                record["status"] = "not_started"
        batch.update(status="interrupted", exit_code=128 + getattr(error, "signal_number", 2))
        atomic_json(target, batch)
        raise


def publish_batch(root, lock, batch_result):
    """Publish every successful branch with the real full/light App validator.

    This does not hold/reacquire a second lock or rerun native tools. The caller
    owns the existing outer lock for execution, archive creation and publication.
    """
    try:
        from refinement_commit import layout_and_lock, publish_result, current_publication, release_published_stages
        from refinement_delivery import build_delivery, validate_delivery, delivery_generation
    except ModuleNotFoundError:
        from .refinement_commit import layout_and_lock, publish_result, current_publication, release_published_stages
        from .refinement_delivery import build_delivery, validate_delivery, delivery_generation
    layout = layout_and_lock(root, lock)
    batch = batch_result["batch"]
    if not batch["tools"] or batch['status'] == 'no_remaining_gaps':
        return batch_result
    results = batch_result["staged_results"]
    if batch["status"] == "invalidated":
        raise ToolError("shared-input-invalidated refinement results cannot be published")
    try:
        check_seal(batch.get("baseline_inputs", {}))
        check_seal(batch.get("reads_inputs", {}))
    except (OSError, ValueError) as error:
        batch.update(status="invalidated", exit_code=1, invalidation_error=str(error))
        for row in batch["tools"].values():
            if row["status"] == "staged":
                row["status"] = "invalidated"
        results.clear()
        batch_result["exit_code"] = 1
        atomic_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"), batch)
        raise
    for tool, result in results.items():
        record = batch["tools"][tool]
        if record["status"] not in {"staged", "published"}:
            continue
        phase = telemetry.begin("delivery", "gap." + tool, batch=batch["batch_id"], tool_attempt=record.get("run_id")) if telemetry else None
        try:
            previous = current_publication(layout.root, tool)
            if (previous and previous["run_id"] == result["run_id"]
                    and previous["areas"]["report"]["new"]["files"].get("manifest.json") == record["report"]["manifest_sha256"]
                    and previous["delivery_validation"].get("generation_sha256") == fingerprint(
                        delivery_generation(layout.root, result, record["report"]))):
                record.update(status="published", publication_transaction=previous["transaction"], phase="published")
                if layout.project_delivery:
                    release_published_stages(layout,tool,result,record,previous,None,batch)
                continue
            record["phase"] = "app_delivery"
            delivery = build_delivery(layout.root, result, record["report"])
            record["phase"] = "publication"
            receipt = publish_result(layout.root, lock, result, record["report"], delivery, validate_delivery)
            record.update(status="published", publication_transaction=receipt["transaction"], phase="published")
            if layout.project_delivery:
                release_published_stages(layout,tool,result,record,receipt,Path(delivery),batch)
        except Exception as error:
            record.update(status="failed", error_type=type(error).__name__, error=str(error))
        finally:
            if telemetry:
                telemetry.end(phase, "failed" if record["status"] == "failed" else "success")
        atomic_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"), batch)
    failed = any(row["status"] != "published" for row in batch["tools"].values())
    success = any(row["status"] == "published" for row in batch["tools"].values())
    batch.update(status="partial_failure" if failed and success else "failed" if failed else "published", exit_code=int(failed))
    try:
        batch["overview"] = render_overview(layout.root, batch, results)
    except Exception as error:
        batch.update(overview_error={"type": type(error).__name__, "message": str(error)}, exit_code=1)
        if not failed:
            batch["status"] = "report_failed"
    atomic_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"), batch)
    batch_result["exit_code"] = batch["exit_code"]
    return batch_result


if __name__ == "__main__":
    try:
        value = {"result": _worker(json.loads(Path("request.json").read_text()))}
    except Exception as exc:
        value = {"error": f"{type(exc).__name__}: {exc}"}
    Path("result.json").write_text(json.dumps(value))
