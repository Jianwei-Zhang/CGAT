"""DEGAP adapter for the multi-tool refinement runner (no scheduler submission).

Stages a real sourced Final Path publication. The caller owns the workspace lock,
resume selection, per-tool error isolation and final/report/App publication.
"""
from __future__ import annotations

from dataclasses import replace
import json
import hashlib
from pathlib import Path
import subprocess
import sys
import uuid
import time
from datetime import datetime, timezone

try:
    from project_minimap import project_policy
    from refinement_short_island import IslandContext, census, read_locators, diagnostic
    from refinement_reads import shared_cache, prepare_degap_parts, prepare_degap_parts_for_subtraction
    from workspace_layout import automatic_dir, WorkspaceLayout, workspace_join
    from post_lgz_degap import IndexedFasta, check_environment, digest, stat_key, atomic_json, read_groups
    from runtime_verification import fast_digest, strict_verify
    from refinement_path import identity, source_blocks, PathError
    from refinement_sources import FastaCatalog, unused_bridge_pool
    from refinement_admission import degap_proposal, degap_family_proposal, exclude_conflicts, preserve_joint_sources
    from refinement_native_trace import CLOSED_GAP_POLICY, closed_gap_edits
    from refinement_publication import prepare_publication, verify_baseline
    from refinement_tools import validate_runtime, load_lock, verify_directory_links, equivalent_tool_runtime_sha256s
    from refinement_recipes import make_invocation, prepare_native_reads, _conversion_flight
    from refinement_presets import effective as effective_degap, needs_degap_parts
    from refinement_read_subtraction import prepare_read_subtraction_for_conversions, resolve_workspace_telomere_motif
    from refinement_degap_units import ENGINE_REVISION as PIN, FAMILY, family_result
    from refinement_native_checkpoint import execute as execute_native, validate_native_job_summary
except ModuleNotFoundError:
    from .project_minimap import project_policy
    from .refinement_short_island import IslandContext, census, read_locators, diagnostic
    from .refinement_reads import shared_cache, prepare_degap_parts, prepare_degap_parts_for_subtraction
    from .workspace_layout import automatic_dir, WorkspaceLayout, workspace_join
    from .post_lgz_degap import IndexedFasta, check_environment, digest, stat_key, atomic_json, read_groups
    from .runtime_verification import fast_digest, strict_verify
    from .refinement_path import identity, source_blocks, PathError
    from .refinement_sources import FastaCatalog, unused_bridge_pool
    from .refinement_admission import degap_proposal, degap_family_proposal, exclude_conflicts, preserve_joint_sources
    from .refinement_native_trace import CLOSED_GAP_POLICY, closed_gap_edits
    from .refinement_publication import prepare_publication, verify_baseline
    from .refinement_tools import validate_runtime, load_lock, verify_directory_links, equivalent_tool_runtime_sha256s
    from .refinement_recipes import make_invocation, prepare_native_reads, _conversion_flight
    from .refinement_presets import effective as effective_degap, needs_degap_parts
    from .refinement_read_subtraction import prepare_read_subtraction_for_conversions, resolve_workspace_telomere_motif
    from .refinement_degap_units import ENGINE_REVISION as PIN, FAMILY, family_result
    from .refinement_native_checkpoint import execute as execute_native, validate_native_job_summary

RECIPE = "cgat.degap.family-junction.v3"
ADAPTER_FILES = ("refinement_short_island.py", "refinement_degap.py", "refinement_admission.py", "refinement_path.py",
                 "refinement_sources.py", "refinement_publication.py", "refinement_tools.py",
                 "refinement_recipes.py", "refinement_reads.py", "refinement_presets.py", "refinement_read_subtraction.py",
                 "refinement_native_trace.py", "refinement_native_checkpoint.py",
                 "refinement_native_units.py", "refinement_native_runner.py", "refinement_degap_units.py", "refinement_tgs_units.py", "refinement_lr_units.py")


def bind_lineage(root, identities):
    """Optional lineage files participate in both recipe and native unit identity."""
    inputs = {}
    for name in ("metadata/grt_q0_selection.json", "metadata/grt_events.jsonl", "metadata/grt_q0_freeze.json",
                 "grt/checkpoints/finalize.json"):
        path = workspace_join(root, name)
        if not path.is_file():
            continue
        try:
            before = stat_key(path)
            inputs[name] = digest(path)
        except (FileNotFoundError, PermissionError):
            continue  # No initial binding: no authority based on this optional input.
        if stat_key(path) != before:
            raise PathError("LGZ lineage changed while fingerprinting: " + name)
        identities[path] = before
    return inputs


def island_context(root, baseline, fasta, recipe, shared, edits):
    hashes = recipe["island_lineage"]
    if (not {"metadata/grt_q0_selection.json", "metadata/grt_events.jsonl"} <= hashes.keys() or
            not any(len(e.gap_ids) == 2 and ((e.evidence.get("bridge") or {}).get("assessment") or {}).get("locus_proof") for e in edits)):
        return None
    values = {}
    for name, expected in hashes.items():
        path = workspace_join(root, name)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise PathError("Bound LGZ lineage changed: " + name)
        values[name] = [json.loads(line) for line in raw.splitlines() if line.strip()] if name.endswith(".jsonl") else json.loads(raw)
    freeze = values.get("metadata/grt_q0_freeze.json")
    if freeze is not None and freeze.get("selection_sha256") != hashes["metadata/grt_q0_selection.json"]:
        raise PathError("Q0 selection differs from donor freeze")
    events = values["metadata/grt_events.jsonl"]
    final = values.get("grt/checkpoints/finalize.json")
    if final is not None:
        f = final.get("fingerprint_payload", {})
        if (f.get("events_sha256") != identity(events) or f.get("final_path_sha256") != recipe["baseline_final_path_sha256"]
                or final.get("input_fingerprint") != identity(f)):
            raise PathError("LGZ events or path differ from finalization checkpoint")
    protection_id = None
    if freeze is not None:
        # Reconstruct the authorization identity written by apply_filter, without
        # loading all source sequences or rerunning an LGZ decision.
        try:
            from lgz_core import source_intervals as auth
        except ModuleNotFoundError:
            from .lgz_core import source_intervals as auth
        selection = values["metadata/grt_q0_selection.json"]["construction"]
        chromosomes = {name for name, search in selection["searches"].items() if search["path"] is not None}
        chromosomes.update(r["record"] for r in selection.get("primary_fallback", {}).get("records", ()))
        prefix = auth.stable_id(auth.POLICY_VERSION, [hashes["metadata/grt_q0_freeze.json"], sorted(chromosomes)])
        protection_id = auth.stable_id(auth.POLICY_VERSION, [prefix, digest(Path(auth.__file__))])
    return IslandContext(baseline, recipe["baseline_final_path_sha256"], recipe["baseline_sha256"],
                         values["metadata/grt_q0_selection.json"], events, hashes, read_locators(shared, edits), census(fasta, edits), protection_id)


def no_fill_diagnostics(root, native, rows, artifacts):
    """Join no-fill summaries to the sealed job configuration, never a guessed filename."""
    pending = [(i, r) for i, r in enumerate(rows) if r.get("filled") is not True and
               (r.get("report_direction") == "bidirectional" or diagnostic(r))]
    if not pending:
        return {}
    def sealed(path):
        expected = artifacts.get(path.relative_to(root).as_posix())
        if not expected or digest(path) != expected:
            raise PathError("Unfilled DEGAP job differs from sealed result: " + path.name)
        return expected
    config = native / "03.gap_filling/job_manager_config.json"
    sealed(config)
    families = {(j["chromosome"], j["gap_id"]): j for j in json.loads(config.read_text())["jobs"] if j["direction"] == "bidirectional"}
    result = {}
    for i, row in pending:
        job = families.get((row["chromosome"], row["gap_id"]))
        if not job or Path(job["job_name"]).name != job["job_name"]:
            raise PathError("Unfilled DEGAP row does not identify a family job")
        directory = native / "03.gap_filling" / job["job_name"]
        if Path(job["job_dir"]) != directory:
            raise PathError("Unfilled DEGAP job has an unexpected directory")
        manifest_hash = sealed(directory / FAMILY)
        manifest = family_result(directory)
        diag = manifest.get("diagnostic_bridge")
        if diag != row.get("diagnostic_bridge") or manifest["status"] == "closed":
            raise PathError("Unfilled gap summary differs from sealed family")
        if diag is not None:
            gap = job["gap_info"]
            if (row.get("status") != manifest["status"] or (row.get("gap_start"), row.get("gap_end")) != (gap["start"], gap["end"])):
                raise PathError("Diagnostic stop or locus differs from sealed job")
            if row.get("final_sequence_file") or row.get("bridge") is not None or row.get("junction") is not None:
                raise PathError("Unfilled diagnostic row selects a candidate")
            result[i] = {"family_manifest_sha256": manifest_hash,
                         "diagnostic_bridge": diag, "family_status": manifest["status"], "reason": diag["assessment"]["reason"]}
    return result


def verify_engine(engine_root: Path) -> dict:
    manifest = json.loads((engine_root / "SOURCE.json").read_text())
    if manifest.get("revision") != PIN or manifest.get("schema") != "gpm.degap.runtime.v1":
        raise PathError("DEGAP source revision does not match the pinned recipe")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise PathError("DEGAP source content manifest is missing")
    for name, expected in files.items():
        if Path(name).is_absolute() or ".." in Path(name).parts or digest(engine_root / name) != expected:
            raise PathError(f"DEGAP pinned source differs: {name}")
    actual_python = {p.relative_to(engine_root).as_posix() for p in engine_root.rglob("*.py")}
    if actual_python != {name for name in files if name.endswith(".py")}:
        raise PathError("DEGAP runtime contains unpinned Python source")
    return manifest


def verify_external_bridge(source, pool, catalog, candidate):
    member = (pool or {}).get('members', {}).get(source['id'])
    if not member:
        raise PathError('Bridge source absent from sealed candidate pool')
    locator = dict(dataset=member['dataset'], contig=member['contig'], start=source['start']+1,
                   end=source['end'], orientation=source['strand'])
    h = hashlib.sha256()
    for block in source_blocks(locator, catalog):
        h.update(block)
    if h.hexdigest() != source['sha256']:
        raise PathError('Bridge source interval does not reconstruct')
    if candidate:
        candidate_hash = hashlib.sha256()
        cname, (size, *_) = next(iter(candidate.records.items()))
        for block in candidate.blocks(cname, 0, size):
            candidate_hash.update(block.upper())
        if h.digest() != candidate_hash.digest():
            raise PathError('External bridge differs from native integration')
    return locator


def materialize_patches(edits, catalog, accepted_dir, *, tool="degap"):
    """Retain only inserted sequence in the permanent CGAT source dataset.

    Native full candidates remain untouched in 03_native; the evidence retains
    their exact original source slices. No chromosome is relabeled as a patch.
    """
    patch_edits = [edit for edit in edits if edit.replacement]
    if not patch_edits:
        return edits
    patch_file = accepted_dir / "patches.fa"
    dataset = "cgat_refinement_" + tool + "_" + accepted_dir.name
    if any(name == dataset for name, _ in catalog.sources):
        raise PathError("refinement dataset identity collides with an original dataset")
    lengths = {}
    with patch_file.open("xb") as stream:
        for edit in patch_edits:
            stream.write(b">" + edit.edit_id.encode("ascii") + b"\n")
            length = 0
            for block in source_blocks(edit.replacement, catalog):
                stream.write(block)
                length += len(block)
            stream.write(b"\n")
            lengths[edit.edit_id] = length
    result = []
    for edit in edits:
        if edit.replacement:
            catalog.register(dataset, edit.edit_id, patch_file, origin="refinement:" + tool)
            evidence = {**edit.evidence, "native_source": edit.replacement}
            replacement = {"dataset": dataset, "contig": edit.edit_id, "start": 1,
                           "end": lengths[edit.edit_id], "orientation": "+"}
            result.append(replace(edit, replacement=replacement, evidence=evidence))
        else:
            result.append(edit)
    return result


def _stage_degap(root: Path, groups: dict, threads: int, *, run_id: str) -> dict:
    stage_started = time.monotonic()
    stage_started_at = datetime.now(timezone.utc).isoformat()
    """Execute the pinned tool and stage final artifacts, or propagate failure.

    No success is returned until source reconstruction has finished. Input/output
    receipts are suitable for the outer runner to validate before cache reuse.
    """
    root = root.resolve()
    layout = WorkspaceLayout.detect(root)
    if layout.version != 2:
        raise PathError(
            "post-LGZ refinement requires explicit migration to the numbered workspace"
        )
    if type(threads) is not int or threads < 1:
        raise PathError("refinement thread budget must be positive")
    run_id = run_id or uuid.uuid4().hex
    if len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
        raise PathError("invalid refinement run identity")
    groups = read_groups(
        {"schema_version": 2, "purpose": "post_lgz_degap_v1", **groups}
    )
    check_environment(root, groups["hifi"] + groups["ont"])
    tools_root = Path(__file__).resolve().parent
    engine_root = tools_root / "degap_core"
    engine_manifest = verify_engine(engine_root)
    lock = load_lock()
    runtime = validate_runtime(lock=lock, tool="degap")
    paths = {name: layout.path(f"04_refinement/01_degap/{name}/{run_id}")
             for name in ("01_inputs", "02_jobs", "03_native", "04_accepted", "05_report")}
    if paths["03_native"].exists() or paths["03_native"].is_symlink():
        raise PathError("native attempt directory already exists; validated resume must be explicit")
    # Native program creates 03_native itself. No previously completed attempt is overwritten.
    for name in ("01_inputs", "02_jobs", "04_accepted", "05_report"):
        paths[name].mkdir(parents=True, exist_ok=False)
    catalog = FastaCatalog(root, root / ".runtime/refinement/01_degap" / run_id / "indexes")
    catalog.load_workspace()
    baseline_path = workspace_join(root, "metadata/grt_final_path.json")
    baseline_identity = stat_key(baseline_path)
    baseline_digest = digest(baseline_path)
    baseline = json.loads(baseline_path.read_text())
    baseline_fasta = layout.path(baseline["q4_relpath"])
    fasta = IndexedFasta(baseline_fasta, catalog.index_directory / "baseline.fa")
    gaps = verify_baseline(baseline, catalog, fasta)
    if stat_key(baseline_path) != baseline_identity:
        raise PathError("baseline Final Path changed during validation")
    identities = {baseline_path: baseline_identity, baseline_fasta: stat_key(baseline_fasta)}
    reads_manifest = []
    for kind, reads in groups.items():
        for raw in reads:
            path = Path(raw)
            if not gaps:
                if not path.is_file():
                    raise PathError("requested reads input is missing")
                reads_manifest.append({"technology": kind, "path": str(path), "not_consumed": True,
                                       "reason": "no_remaining_gaps"})
                continue
            before = stat_key(path)
            sha256 = fast_digest(path)
            if stat_key(path) != before:
                raise PathError("reads changed while fingerprinting")
            identities[path] = before
            reads_manifest.append({"technology": kind, "path": str(path), "sha256": sha256})
    parameters = effective_degap(root)
    recipe = {"schema": RECIPE, "tool": "degap", "extension_parameters": parameters,
              "lock_parameters": lock["tools"]["degap"].get("parameters", {}),
              "version": lock["tools"]["degap"]["version"], "revision": PIN,
              "engine_manifest_sha256": identity(engine_manifest), "runtime_sha256": identity(runtime),
              "tool_lock_sha256": identity(lock), "reads": reads_manifest,
              "baseline_source_files": catalog.baseline_bindings(), "baseline_sha256": digest(baseline_fasta), "baseline_final_path_sha256": baseline_digest,
              "adapter_sources": {name: digest(tools_root / name) for name in ADAPTER_FILES}}
    recipe["island_lineage"] = bind_lineage(root, identities) if gaps else {}
    shared = prepare_native_reads('degap', groups, shared_cache(layout), shared_degap=True, include_degap_parts=False)['conversions'] if gaps else {}
    sub_mode = parameters.get("read_subtraction", "auto")
    read_subtraction = {}
    if gaps and shared and sub_mode in ("shadow", "auto"):
        motif = resolve_workspace_telomere_motif(root)
        baseline_bp = sum(int(c.get("length", 0)) for c in baseline.get("chromosomes", ())) or None
        read_subtraction = prepare_read_subtraction_for_conversions(
            shared,
            baseline_fasta,
            mode=sub_mode,
            threads=threads,
            policy=project_policy(root),
            motif=motif,
            edge=parameters.get("edge", 500),
            allow_step3_reuse=False,
            target_count=len(gaps),
            baseline_bp=baseline_bp,
        )
    if gaps and shared:
        cache_root = shared_cache(layout)
        for kind, conversion in shared.items():
            sub = read_subtraction.get(kind)
            if sub and sub.get("mode") == "auto":
                sub_fasta = Path(sub["output_fasta"])
                if needs_degap_parts(parameters, sub_fasta):
                    parts_dir = prepare_degap_parts_for_subtraction(sub)
                    if parts_dir is not None:
                        sub["parts"] = str(parts_dir)
                continue
            fasta_path = Path(conversion['fasta'])
            if needs_degap_parts(parameters, fasta_path):
                with _conversion_flight(cache_root, groups[kind]):
                    conversion['parts'] = str(prepare_degap_parts(conversion))
    pool = unused_bridge_pool(catalog, baseline, shared_cache(layout)) if gaps else None
    dependencies = {}
    if pool:
        recipe['bridge_pool'] = pool
        dependencies[pool['path']] = pool['sha256']
        identities[Path(pool['path'])] = stat_key(Path(pool['path']))
    for kind, conversion in shared.items():
        parent = Path(conversion['fasta']).parent
        members = [*(parent / name for name in conversion['outputs']), parent / 'conversion.json']
        if conversion.get('parts'):
            members.extend(sorted(Path(conversion['parts']).iterdir()))
        for path in members:
            identities[path] = stat_key(path)
            dependencies[str(path)] = fast_digest(path)
        if kind in read_subtraction:
            sub = read_subtraction[kind]
            receipt_path = Path(sub['receipt_path'])
            identities[receipt_path] = stat_key(receipt_path)
            dependencies[str(receipt_path)] = digest(receipt_path)
            for extra_key in ('output_fasta', 'output_fai', 'subtracted_ids'):
                raw_extra = sub.get(extra_key)
                if raw_extra:
                    extra_path = Path(raw_extra)
                    if extra_path.is_file():
                        identities[extra_path] = stat_key(extra_path)
                        dependencies[str(extra_path)] = fast_digest(extra_path)
            if sub.get('parts'):
                for part_path in sorted(Path(sub['parts']).iterdir()):
                    identities[part_path] = stat_key(part_path)
                    dependencies[str(part_path)] = fast_digest(part_path)
    recipe['shared_reads'] = {k:v for k,v in dependencies.items() if not pool or k != pool['path']}
    if read_subtraction:
        recipe['read_subtraction'] = {
            kind: {
                'mode': sub['mode'],
                'receipt_path': sub['receipt_path'],
                'receipt_sha256': sub['receipt_sha256'],
                'output_fasta': sub['output_fasta'],
                'baseline_sha256': sub['baseline_sha256'],
                'motif': sub['motif'],
                'reused_from_step3': sub['reused_from_step3'],
            }
            for kind, sub in sorted(read_subtraction.items())
        }
    dependencies.update({str(workspace_join(root, name)): sha for name, sha in recipe["island_lineage"].items()})
    native_invocation = make_invocation("degap", baseline_fasta, groups, paths["03_native"], threads,
                                        runtime=runtime, lock=lock, project_root=root, jobs_dir=paths["02_jobs"],
                                        degap_parameters=parameters, shared_degap=shared, bridge_pool=pool,
                                        read_subtraction=read_subtraction or None,
                                        read_subtraction_override=("off" if gaps and shared else None),
                                        ont_cache_root=(shared_cache(layout) if shared else None))
    # This reader validates native terminal receipts as well as downstream edits.
    # Reuse a native completion only under the same reader and lineage bindings.
    native_invocation = replace(native_invocation, recipe={**native_invocation.recipe,
                                "read_assessment_consumer_sha256": recipe["adapter_sources"]["refinement_short_island.py"]})
    if 'bridge_polisher' in native_invocation.recipe:
        polisher = native_invocation.recipe['bridge_polisher']
        if 'sha256' in polisher:
            dependencies[polisher['path']] = polisher['sha256']
        identities[Path(polisher['path'])] = stat_key(Path(polisher['path']))
        recipe['bridge_polisher'] = polisher
    if "minimap_filter" in native_invocation.recipe:
        recipe["minimap_filter"] = native_invocation.recipe["minimap_filter"]
    atomic_json(paths["01_inputs"] / "recipe.json", recipe)
    command = list(native_invocation.command)
    for relative in engine_manifest["files"]:
        path = engine_root / relative
        identities[path] = stat_key(path)
    for group in (runtime.get("tools", {}), runtime.get("dependencies", {})):
        for record in group.values():
            for relative in record.get("files_sha256", {}):
                # Source-distributed tool paths are relative to their source
                # tree, not prefix. DEGAP uses only conda scientific dependencies.
                if record.get("name"):
                    path = Path(sys.prefix) / relative
                    identities[path] = stat_key(path)
    invocation = {"tool": "degap", "run_id": run_id, "command": command, "threads": threads,
                  "recipe_sha256": identity(recipe), "status": "running", "timing": {"started_at": stage_started_at}}
    atomic_json(paths["02_jobs"] / "invocation.json", invocation)
    native_artifacts, native_summary, completion = {}, {}, None
    if gaps:
        def verify_inputs():
            verify_directory_links(runtime)
            catalog.verify_unchanged()
            if any(stat_key(path) != expected for path, expected in identities.items()):
                raise PathError("baseline, reads, runtime or native evidence changed during refinement")
        input_hashes = {row["path"]: row["sha256"] for row in reads_manifest}
        input_hashes.update(dependencies)
        input_hashes[str(baseline_fasta)] = recipe["baseline_sha256"]
        resolved_prefix = Path(getattr(runtime, "_prefix", None) or sys.prefix).resolve()
        completion = execute_native(root, native_invocation, recipe, paths, invocation, identities, verify_inputs,
                                    chromosomes=set(fasta.records), parameters=lock["tools"]["degap"].get("parameters", {}),
                                    input_hashes=input_hashes, prepared_files=[path for values in groups.values() for path in values],
                                    equivalent_runtime_sha256s=equivalent_tool_runtime_sha256s(resolved_prefix, runtime, "degap"))
        native_artifacts.update(completion["result"]["artifacts"])
        native_summary = completion["result"]["native_assembly"]
        native_report = paths["03_native"] / "03.gap_filling/gap_filling_results.json"
        native_identity = stat_key(native_report)
        native_digest = digest(native_report)
        if native_artifacts.get(native_report.relative_to(root).as_posix()) != native_digest:
            raise PathError("DEGAP report changed after native completion")
        rows = json.loads(native_report.read_text())["gaps"]
        native_jobs = completion["result"]["native_jobs"]
        atomic_json(paths["02_jobs"] / "native_jobs.json", native_jobs)
        jobs_file = paths["02_jobs"] / "native_jobs.json"
        native_artifacts[jobs_file.relative_to(root).as_posix()] = digest(jobs_file)
    else:
        # The successful no-op is explicit and content-bound, not a failed-tool fallback.
        native_report = paths["02_jobs"] / "no_gaps.json"
        atomic_json(native_report, {"reason": "no_remaining_gaps", "baseline_sha256": recipe["baseline_sha256"]})
        rows = []
        native_identity = stat_key(native_report)
        native_digest = digest(native_report)
    identities.setdefault(native_report, native_identity)
    edits, rejected, candidate_artifacts = [], [], {}
    diagnostics = []
    unfilled = no_fill_diagnostics(root, paths["03_native"], rows, native_artifacts)
    accepted_baseline_hashes = {recipe["baseline_sha256"]}
    if not strict_verify():
        _bstat = baseline_path.resolve().stat()
        accepted_baseline_hashes.add(hashlib.sha256(f"stat-v1:{_bstat.st_size}:{_bstat.st_mtime_ns}".encode()).hexdigest())
    for index, row in enumerate(rows):
        covered = [gap.gap_id for gap in gaps if gap.chromosome == row.get("chromosome")
                   and type(row.get("gap_start")) is int and type(row.get("gap_end")) is int
                   and row["gap_start"] - 1 <= gap.start and gap.end <= row["gap_end"]]
        rejection = {"native_job": f"{native_report.relative_to(root)}#gap-{index}", "gap_ids": covered}
        receipt = row.get("bridge") or row.get("diagnostic_bridge") or {}
        assessment = receipt.get("assessment") or {}
        locus = assessment.get("locus_proof")
        if locus and (locus["baseline_sha256"] not in accepted_baseline_hashes or locus["chromosome"] != row["chromosome"]
                      or locus["gap_span0"] != [row["gap_start"] - 1, row["gap_end"]]):
            raise PathError("DEGAP locus proof belongs to a different baseline or gap")
        if assessment and row.get("report_direction") != "bidirectional":
            raise PathError("Assessed DEGAP proposal lacks a sealed family")
        if row.get("filled") is not True:
            if index in unfilled:
                diagnostics.append({**unfilled[index], **rejection})
            continue
        if diagnostic(row):
            raise PathError("A diagnostic DEGAP proposal cannot be marked filled")
        raw = row.get("final_sequence_file")
        if not isinstance(raw, str) or not raw:
            rejected.append({**rejection, "reason": "missing_native_candidate"})
            continue
        candidate_path = Path(raw)
        if not candidate_path.is_absolute():
            candidate_path = paths["03_native"] / candidate_path
        candidate_path = candidate_path.resolve()
        if not candidate_path.is_relative_to(paths["03_native"].resolve()) or not candidate_path.is_file():
            rejected.append({**rejection, "reason": "candidate_outside_native_attempt_or_missing"})
            continue
        before = stat_key(candidate_path)
        sha256 = digest(candidate_path)
        if native_artifacts.get(candidate_path.relative_to(root).as_posix()) != sha256:
            raise PathError("DEGAP candidate changed or was not sealed at native completion")
        dataset = f"native_degap_{run_id}_{index}"
        evidence_args = {"source_dataset": dataset, "native_job": rejection["native_job"], "artifact_sha256": sha256}
        bidirectional = row.get("report_direction") == "bidirectional"
        if bidirectional and row.get("junction") is not None:
            manifest_file = candidate_path.parent / FAMILY
            if native_artifacts.get(manifest_file.relative_to(root).as_posix()) != digest(manifest_file):
                raise PathError("DEGAP junction is not tied to its sealed family result")
            manifest = family_result(candidate_path.parent)
            full_path = candidate_path.parent / manifest["final_sequence"]
            full_before = stat_key(full_path)
            if (native_artifacts.get(full_path.relative_to(root).as_posix()) != digest(full_path)
                    or row.get("bridge") != manifest.get("bridge") or row["junction"] != manifest["junction"]):
                raise PathError("DEGAP full candidate changed after native completion")
            full = IndexedFasta(full_path, catalog.index_directory / f"full-candidate-{index}.fa")
            with candidate_path.open("rb") as file:
                header = file.readline(65536)
                empty = header.startswith(b">") and header.endswith(b"\n") and not file.read(65536).strip()
            candidate = None if empty else IndexedFasta(candidate_path, catalog.index_directory / f"candidate-{index}.fa")
            edit, reason = degap_family_proposal(row, fasta, candidate, full, gaps, **evidence_args,
                                                **lock["tools"]["degap"]["parameters"])
            if edit:
                edit = replace(edit, evidence={**edit.evidence, "family_manifest_sha256": native_artifacts[manifest_file.relative_to(root).as_posix()]})
            if edit and (row.get('bridge') or {}).get('bridge_method') == 'external_contig_bridge':
                locator = verify_external_bridge(row['bridge']['source'], pool, catalog, candidate)
                edit = replace(edit, evidence={**edit.evidence, 'assembly_bridge_source': locator})
            if stat_key(full_path) != full_before:
                raise PathError("DEGAP full candidate changed during admission")
        else:
            candidate = IndexedFasta(candidate_path, catalog.index_directory / f"candidate-{index}.fa")
            # A full-family result without a junction uses the same exact-anchor
            # proof, with the new explicit 0-based inclusive replace coordinates.
            placement = ({**row, "replace_start": row["replace_start"] + 1,
                          "replace_end": row["replace_end"] + 1}
                         if bidirectional and type(row.get("replace_start")) is int
                         and type(row.get("replace_end")) is int else row)
            edit, reason = degap_proposal(placement, fasta, candidate, gaps, **evidence_args)
        if stat_key(candidate_path) != before:
            raise PathError("native candidate changed during admission")
        candidate_artifacts[candidate_path.relative_to(root).as_posix()] = sha256
        if edit:
            if edit.replacement:
                catalog.register(dataset, edit.replacement["contig"], candidate_path, origin="native:degap")
            edits.append(edit)
        else:
            rejected.append({**rejection, "reason": reason})
    edits, conflicting = exclude_conflicts(edits)
    rejected += conflicting
    context = island_context(root, baseline, baseline_fasta, recipe, shared, edits)
    edits, ambiguous = preserve_joint_sources(edits, fasta, catalog, gaps, island_context=context)
    rejected += ambiguous
    edits, withheld = closed_gap_edits(edits, gaps, catalog, tool="degap")
    edits = materialize_patches(edits, catalog, paths["04_accepted"])
    verify_directory_links(runtime)
    if any(stat_key(path) != expected for path, expected in identities.items()):
        raise PathError("baseline or reads changed during refinement")
    catalog.verify_unchanged()
    invocation["timing"].update(before_publication_seconds=time.monotonic() - stage_started,
                                admission_finished_at=datetime.now(timezone.utc).isoformat())
    execution = {**invocation, "status": "success", "baseline_sha256": recipe["baseline_sha256"],
                 "native_executed": bool(gaps) and not completion["reused"], "native_outcome": "completed" if gaps else "no_remaining_gaps",
                 "skip_reason": None if gaps else "no_remaining_gaps",
                 "diagnostic_bridges": diagnostics, "gap_policy": CLOSED_GAP_POLICY, "withheld_candidates": withheld,
                 "recipe": recipe, "native_assembly": native_summary,
                 "artifacts": {native_report.relative_to(root).as_posix(): native_digest, **native_artifacts, **candidate_artifacts,
                               **{workspace_join(root, name).relative_to(root).as_posix(): sha for name, sha in recipe["island_lineage"].items()}}}
    atomic_json(paths["02_jobs"] / "execution.json", execution)
    staging = root / ".runtime/refinement/01_degap" / run_id / "final"
    provenance = prepare_publication(staging, baseline, baseline_fasta, catalog, edits, execution, rejected)
    verify_directory_links(runtime)
    if any(stat_key(path) != expected for path, expected in identities.items()):
        raise PathError("baseline, reads or native evidence changed during publication staging")
    atomic_json(paths["05_report"] / "report.json", provenance)
    atomic_json(paths["02_jobs"] / "invocation.json", {**invocation, "status": "staged", "native_status": "success",
                "provenance_sha256": digest(staging / "provenance.json")})
    return {"tool": "degap", "run_id": run_id, "staging": str(staging), "provenance": provenance}



def stage_degap(root: Path, groups: dict, threads: int, *, run_id: str | None = None) -> dict:
    run_id = run_id or uuid.uuid4().hex
    if len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
        raise PathError("invalid refinement run identity")
    invocation_path = automatic_dir(root, 'degap') / "02_jobs" / run_id / "invocation.json"
    # Do not change an existing attempt, including its failure receipt.
    if invocation_path.parent.exists():
        raise PathError("refinement attempt already exists")
    try:
        return _stage_degap(root, groups, threads, run_id=run_id)
    except BaseException as error:
        if invocation_path.is_file():
            invocation = json.loads(invocation_path.read_text())
            invocation.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                              error_type=type(error).__name__, error=str(error))
            atomic_json(invocation_path, invocation)
        raise
