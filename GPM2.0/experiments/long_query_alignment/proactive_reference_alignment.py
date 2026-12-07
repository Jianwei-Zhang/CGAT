#!/usr/bin/env python3
"""Direct length routing with original index context; private candidates only.

No whole-input trial, failure-driven bisection, singleton assertion replay or
whole-input parameter sweeps. Ordinary calibration has its own finite pilot.
The standalone CLI remains PLAN ONLY by default; the internal
Server adapter owns prepared-workspace permission and atomic publication. This
module only produces candidates and optional private-source admission. Durable
group resume remains a separate integration gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time

import approximate_reference_cells as ap
import adaptive_ordinary_controller as oc
import guided_alignment as ga
import native_chain_state as nst
import native_first as nf
import minimap_options as mo
import ordinary_partition_alignment as opa
import recovery_publication as rp
import proactive_reference_plan as pp
import proactive_publication as pub
import proactive_resume as pr
import selective_reference_alignment as sr
import windowed_alignment as wa
import ordinary_tool_transition as ott


def query_identity(catalog):
    """Reuse the scanner's actual byte hash instead of hashing the FASTA twice."""
    _, inode, size, mtime_ns, ctime_ns = catalog.identity
    return dict(source=catalog.source, inode=inode, size=size, mtime_ns=mtime_ns,
                ctime_ns=ctime_ns, sha256=catalog.source_sha256)


def first_part_threshold(mm, part, root, args):
    """Run unchanged mapper on zero queries, only for an all-long input.

    No sequence is skipped: every original query has its own subsequent cell.
    The first original MMI part supplies the same default threshold that upstream
    retains across the remaining index parts. This is not an alignment trial.
    """
    directory = root / "first-part-metadata"
    directory.mkdir()
    empty = directory / "empty.fa"
    empty.write_bytes(b"")
    output = directory / "empty.paf"
    command = [mm, "-x", "asm10", *mo.seed_flags(getattr(args,"minimap_filter",None)), "-t", str(args.threads), "-o", str(output), part["path"], str(empty)]
    execution = wa.run_command(command, directory, "metadata", args.timeout, args.memory_gib)
    if output.read_bytes() or execution.get("returncode") != 0:
        raise wa.ExperimentError("first-part metadata pass was not a successful zero-query pass")
    mid = sr.read_shared_mid_occ(directory / "metadata.stderr", 1)
    return mid, {"kind": "zero_query_first_original_part", "mid_occ": mid,
                 "execution": execution, "stderr_sha256": wa.sha256(directory / "metadata.stderr"),
                 "part_sha256": part["sha256"], "alignment_queries": 0}


def add_empty_cell(merger, root, result, name, part):
    """An explicit zero-candidate cell, never a fabricated native-success row.

    Caller must retain the two independent successful window/coarse executions.
    This is candidate assembly, NOT formal publication admission.
    """
    public = root / "guided.experimental.paf"
    paths = (public, root / "whole-query.chains.paf", root / "windows/raw.windows.paf",
             root / "windows/stitched.experimental.paf")
    empty_sha = hashlib.sha256(b"").hexdigest()
    if (result.get("status") != "no_candidates_in_original_part"
            or result.get("original_inputs_unchanged") is not True
            or result.get("output_sha256") != empty_sha
            or any(not p.is_file() or p.is_symlink() or p.stat().st_size != 0 for p in paths)):
        raise wa.ExperimentError("empty original-part cell lacks independent zero-candidate evidence")
    for path in (root / "whole-query.execution.json", root / "windows/map.execution.json"):
        receipt = json.loads(path.read_bytes())
        if receipt.get("returncode") != 0 or "interrupted" in receipt:
            raise wa.ExperimentError("empty cell mapping did not complete")
    merger.add_no_candidates(public, name, part["part_index"])
    pair = {"part_index": part["part_index"], "query": name, "rows": 0,
            "public_path": str(public), "path": str(public),
            "public_sha256": empty_sha, "sha256": empty_sha,
            "ordered_candidate_path_equal": True, "scope": "no_candidates_in_original_part"}
    return pair


def experiment(args, *, prepared_workspace=None, admit_output=True, resume_identity=None):
    args = argparse.Namespace(**vars(args))
    args.target, args.query = args.target.resolve(), args.query.resolve()
    root = args.out.resolve()
    if (root.exists() and (resume_identity is None or not (root / pr.STATE).is_file())) or args.out.is_symlink() or not root.parent.is_dir():
        raise wa.ExperimentError("fresh private proactive output directory required")
    pp.check_prepared_scope(root, prepared_workspace)
    if args.target.resolve() == args.query.resolve():
        raise wa.ExperimentError("initial reference mapping only; self-alignment is unsupported")
    if args.threads < 1 or (args.timeout is not None and args.timeout < 1) or args.memory_gib < 0:
        raise wa.ExperimentError("invalid proactive mapping resources")
    executable = shutil.which(args.minimap2)
    if not executable:
        raise wa.ExperimentError("minimap2 unavailable")
    mm = str(Path(executable).resolve())
    root.mkdir(mode=0o700, exist_ok=resume_identity is not None)
    cache = pr.Checkpoint(root, resume_identity)
    assignment_limits = oc.pilot.quality.assignment_limits(getattr(args, "assignment_coverage", 0.60), getattr(args, "assignment_policy", "v1"))
    report = {"schema": 1, "status": "running", "production_ready": False, "result_published": False,
              "routing_mode": "proactive_query_length", "partial_PAF_reused": False,
              "whole_input_failure_trial": False, "bisection": False, "singleton_assertion_replay": False,
              "parts": [], "publication_admission": "closed_pending_proactive_contract", "cache_reused": cache.reused}
    report.update(oc.pilot.quality.assignment_identity(assignment_limits))
    try:
        catalog = pp.scan_query(args.query)
        reference_windows = prepared_workspace is not None and getattr(args, "approximate_initial_reference", False)
        if reference_windows:
            catalog = catalog.with_reference_windows(True)
            plan = pp.make_plan(catalog, pp.WindowPolicy(ap.CORE_BASES, ap.CONTEXT_BASES))
        else:
            plan = pp.make_plan(catalog)
        cache.bind("query", query_identity(catalog))
        policy = {"target": str(args.target), "threads": args.threads,
                  "window": plan["window_policy"], "threshold": plan["risk_threshold"]}
        if reference_windows:
            policy["initial_reference_window_min_bp"] = pp.INITIAL_REFERENCE_WINDOW_MIN_BP
        fraction = getattr(args,"minimap_filter",None)
        if fraction is not None:
            policy["minimap_filter"] = mo.seed_fraction(fraction)
            report["minimap_filter"] = fraction
        policy.update(oc.pilot.quality.assignment_identity(assignment_limits))
        cache.bind("policy", policy)
        execution_tool = None
        transition = cache.data.get("execution_tool_transition")
        if transition is not None:
            checked = ott.verify_transition(transition)
            if mm != checked["execution"]["path"]:
                raise wa.ExperimentError("cross-tool execution binary path differs from transition")
            execution_tool = {"path": mm, **nf.source_identity(Path(mm))}
            if execution_tool["sha256"] != checked["execution"]["sha256"]:
                raise wa.ExperimentError("cross-tool execution binary changed")
            mm = checked["origin"]["path"]
            report["execution_tool_transition"] = checked
        tool = nf.source_identity(Path(mm))
        cache.bind("tool", tool)
        groups = cache.groups(catalog, plan, prepared_workspace=prepared_workspace)
        wa.write_json(root / "query-catalog.json", {"source": catalog.source,
            "source_sha256": catalog.source_sha256, "records": [pp.asdict(r) for r in catalog.records]})
        wa.write_json(root / "routing-plan.json", plan)
        report.update(query=query_identity(catalog), plan=plan, groups=groups, tool={"path": mm, **tool})
        native_args = argparse.Namespace(**vars(args))
        if prepared_workspace is not None:
            native_args.timeout = None  # Preserve the original Server native command's unlimited wall time.
        ordinary_budget = oc.automatic_budget()
        ordinary_lengths = catalog.ordinary_lengths()
        ordinary_requested = (prepared_workspace is not None and getattr(args, "adaptive_ordinary", False)
            and bool(ordinary_lengths) and oc.pilot.plan(ordinary_budget.reference_bases, ordinary_lengths,
                explicit_filter=fraction, budget=ordinary_budget)["enabled"])
        def normal_native():
            if execution_tool is not None:
                raise wa.ExperimentError("cross-tool continuation cannot restart a whole native mapping")
            reference = nf.source_identity(args.target.resolve())
            cache.bind("reference", reference)
            native = cache.ordinary(mm, args.target, args.query, fraction=fraction)
            if native is None:
                pr.archive_partial(root / "ordinary-native")
                native = nf.attempt(mm, args.target, args.query, root / "ordinary-native", native_args)
                if native["status"] == "native_success":
                    cache.save_ordinary()
            if native["status"] != "native_success":
                raise wa.ExperimentError("ordinary native mapping failed; no automatic failure recovery")
            catalog.require_unchanged()
            if not nf.identity_unchanged(args.target.resolve(), reference) or not nf.identity_unchanged(Path(mm), tool):
                raise wa.ExperimentError("native source/tool changed")
            report.update(status="proactive_candidate_complete", routing_mode="native_complete_unchanged",
                reference=reference, native=native, output_path=native["path"], output_sha256=native["paf_sha256"],
                native_row_bytes_preserved=True, original_inputs_unchanged=True, recovered_query_part_cells=0,
                companion_required=False, native_confidence_unchanged=True)
            return report
        # Keep the ordinary small-input fast path and already completed legacy
        # whole-input data. Enabling an optimization must not discard that data.
        native_child = root / "ordinary-native/native-attempt.json"
        complete_native_child = native_child.exists() and pr.read_json(native_child).get("status") == "native_success"
        if not plan["long_queries"] and (not ordinary_requested or cache.get("ordinary") is not None or complete_native_child):
            return normal_native()
        if subprocess.check_output([execution_tool["path"] if execution_tool else mm, "--version"], text=True, timeout=5).strip() != "2.31-r1302":
            raise wa.ExperimentError("long-query original-state recovery requires minimap2 2.31-r1302")
        bundle = None
        def require_bundle():
            nonlocal bundle
            if bundle is None:
                bundle = nst.validate_bundle(getattr(args, "native_state_bundle", None))
                pinned = getattr(args, "native_companion_binding", None)
                if pinned is not None and any(bundle[k] != pinned[k] for k in ("sha256", "manifest_sha256")):
                    raise wa.ExperimentError("native companion does not match the package binding")
                report["helper"] = bundle
                cache.bind("helper", {k: bundle[k] for k in ("sha256", "manifest_sha256", "platform")})
            return bundle
        target = cache.store(args.target, root / "target.bases", "target-store")
        try:
            ordinary_enabled = ordinary_requested and oc.pilot.plan(sum(r["length"] for r in target.records.values()),
                ordinary_lengths, explicit_filter=fraction, budget=ordinary_budget)["enabled"]
            if not plan["long_queries"] and not ordinary_enabled:
                return normal_native()
            report["reference"] = target.identity
            approximate = bool(plan["long_queries"]) and reference_windows
            ordinary_only = not plan["long_queries"] and ordinary_enabled
            approximate = approximate or ordinary_only
            ordinary_enabled = ordinary_enabled and approximate
            if execution_tool is not None and not approximate:
                raise wa.ExperimentError("cross-tool continuation requires automatic large-reference admission")
            if approximate:
                report.update(routing_mode="adaptive_large_ordinary" if ordinary_only else "adaptive_large_reference",
                              approximate_policy=ap.POLICY, projection_screening=[], native_reviews=[],
                              discarded_projection_screening=[], native_confidence_reconstructed=False)
            else:
                require_bundle()
            cache.bind("reference", target.identity)
            index = cache.index(target, tool["sha256"])
            if index is None:
                if execution_tool is not None:
                    raise wa.ExperimentError("cross-tool continuation cannot replace its historical index")
                for name in ("target.default.mmi", "index-parts", "index-base.json", "index-context.json",
                             "default-index.command.json", "default-index.execution.json", "default-index.stdout", "default-index.stderr"):
                    pr.archive_partial(root / name)
                index = sr.build_default_index(mm, target, root, args, tool["sha256"], reuse_single_part=True)
                cache.save_index(index)
            queries = {r.name: {"length": r.length} for r in catalog.records}
            pr.archive_partial(root / "cells")
            merger = nf.CellMerger(root / "cells", queries, target.records, index["parts"])
            ordinary = next((g for g in groups["groups"] if g["route"] == "native"), None)
            if ordinary is not None:
                ordinary_records = [{"name": name, "length": queries[name]["length"]} for name in ordinary["queries"]]
                native = cache.ordinary(mm, root / "target.default.mmi", ordinary["path"], fraction=fraction,
                    parts=index["parts"], records=ordinary_records)
                adaptive = None
                partial_group = root / "ordinary-native" / opa.RECEIPT
                partition_resume = partial_group.exists() or partial_group.is_symlink()
                if native is None and ordinary_enabled and not partition_resume:
                    controller_root = root / "ordinary-adaptive"
                    # Keep the original native query-batch width/thread budget;
                    # 128-Mb experiment units must not serialize production work.
                    text = mo.batch_size(getattr(native_args, "minimap_batch", None) or "1G")
                    unit_bases = int(text[:-1]) * {"K": 1000, "M": 1000000, "G": 1000000000}[text[-1]] if text[-1] in "KMG" else int(text)
                    if (controller_root / oc.STATE).exists():
                        unit_bases = pr.read_json(controller_root / oc.STATE)["identity"]["plan"]["unit_bases"]
                    native_args.report_progress = True
                    adaptive = oc.execute(controller_root, catalog,
                        {**index, "path": str(root / "target.default.mmi")}, {"path": mm, **tool}, native_args,
                        unit_bases=unit_bases, unit_seconds=native_args.timeout, primary_work=True, execution_tool=execution_tool)
                    if adaptive["status"] != "complete_bounded_policy_candidate":
                        raise wa.ExperimentError("bounded ordinary continuation incomplete: " + adaptive["status"])
                    report["ordinary_adaptive"] = adaptive
                    composed = adaptive["composition"]
                    merger._add(Path(composed["path"]), composed["sha256"], ordinary["queries"], "native", part_index=None)
                    mid = sr.read_shared_mid_occ(root / "ordinary-adaptive/calibration/baseline-0/native.stderr", len(index["parts"]))
                    report["threshold_source"] = {"kind": "completed_default_ordinary_pilot", "mid_occ": mid}
                if native is None and adaptive is None:
                    schedule = opa.plan(native_args, index["parts"], ordinary_records)
                    report["ordinary_schedule_plan"] = schedule
                    partial_group = root / "ordinary-native" / opa.RECEIPT
                    partition_resume = partial_group.exists() or partial_group.is_symlink()
                    if not partition_resume:
                        pr.archive_partial(root / "ordinary-native")
                    if schedule["enabled"] or partition_resume:
                        native = opa.attempt(mm, index["parts"], Path(ordinary["path"]), root / "ordinary-native",
                                             native_args, ordinary_records, schedule)
                        cache.save_ordinary(partitioned=True)
                    else:
                        native = nf.attempt(mm, root / "target.default.mmi", Path(ordinary["path"]), root / "ordinary-native", native_args)
                        if native["status"] == "native_success":
                            cache.save_ordinary()
                if adaptive is not None:
                    pass  # Complete selected native sources were already added above.
                elif native.get("kind") == opa.KIND:
                    for row in native["parts"]:
                        merger.add_native(row["native"], ordinary["queries"], part_index=row["part_index"])
                    mid = native["mid_occ"]
                    threshold_kind = "ordinary_original_parts_mapping"
                else:
                    if native["status"] != "native_success":
                        raise wa.ExperimentError("ordinary group failed; no bisection or failed PAF reuse")
                    merger.add_native(native, ordinary["queries"])
                    mid = sr.read_shared_mid_occ(root / "ordinary-native/native.stderr", len(index["parts"]))
                    threshold_kind = "ordinary_original_index_mapping"
                if adaptive is None:
                    report.update(ordinary_native=native, threshold_source={"kind": threshold_kind, "mid_occ": mid})
            else:
                saved = cache.get("threshold")
                if saved is not None:
                    directory = root / "first-part-metadata"
                    cached = saved.get("execution", {}).get("command", [])
                    prefix = [mm, "-x", "asm10", *mo.seed_flags(fraction), "-t"]
                    old_threads = cached[len(prefix)] if type(cached) is list and len(cached) > len(prefix) else None
                    rp.require(type(old_threads) is str and old_threads.isascii() and old_threads.isdigit()
                               and int(old_threads) > 0, "cached metadata command has invalid actual thread grant")
                    command = [*prefix, old_threads, "-o", str(directory / "empty.paf"),
                               index["parts"][0]["path"], str(directory / "empty.fa")]
                    execution = pub.completed_command(directory, "metadata", root, command)
                    if (saved["execution"] != execution or saved["part_sha256"] != index["parts"][0]["sha256"]
                            or wa.sha256(directory / "metadata.stderr") != saved["stderr_sha256"]
                            or any(rp.regular_under(directory / name, root).stat().st_size != 0 for name in ("empty.fa", "empty.paf"))):
                        raise wa.ExperimentError("cached first-part threshold evidence changed")
                    mid = sr.read_shared_mid_occ(directory / "metadata.stderr", 1)
                    if mid != saved["mid_occ"]:
                        raise wa.ExperimentError("cached threshold changed")
                    report["threshold_source"] = saved
                    cache.reused["threshold_metadata"] += 1
                else:
                    pr.archive_partial(root / "first-part-metadata")
                    mid, report["threshold_source"] = first_part_threshold(mm, index["parts"][0], root, args)
                    cache.mark("threshold", report["threshold_source"])
            for part in index["parts"]:
                part["mid_occ"] = mid
            wa.write_json(root / "index-context.json", index)
            report.update(index_catalog_sha256=wa.sha256(root / "index-context.json"), index_part_count=len(index["parts"]))
            # Query outer loop: each long record gets ONE store, shared across
            # all original index parts, windows and whole-query guidance.
            long_tool = execution_tool if execution_tool is not None else report["tool"]
            review_remaining = ap.TOTAL_REVIEW_SECONDS
            review_index = {**index, "path": str(root / "target.default.mmi")}
            for group in (g for g in groups["groups"] if g["route"] == "long_query"):
                name = group["queries"][0]
                number = next(r.ordinal for r in catalog.records if r.name == name)
                directory = root / f"long-{number:08d}"
                directory.mkdir(exist_ok=cache.enabled)
                if approximate and (directory / "quality-review.json").exists():
                    review_state = pr.read_json(directory / "quality-review.json")
                    if review_state.get("status") == "complete":
                        reviewed = ap.verify_review(directory, group, review_index, long_tool, args)
                        report["native_reviews"].append(reviewed)
                        merger.add_native(reviewed["native"], [name])
                        report["parts"].extend({"query": name, "part_index": p["part_index"],
                            "kind": "reviewed_native", "status": "complete_native_review"} for p in index["parts"])
                        continue
                query = None
                try:
                    for part in index["parts"]:
                        cell = cache.cell(name, part["part_index"])
                        cell_dir = directory / f"part-{part['part_index']:04d}"
                        validator = lambda raw: sr.validate_row(raw, queries, target.records, {name}, "risk")
                        if approximate and (cell is None or cell.get("kind") == ap.POLICY):
                            if query is None:
                                query = cache.store(Path(group["path"]), directory / "query.bases", f"query-store:{number}")
                                if query.identity["sha256"] != group["sha256"] or list(query.records) != [name]:
                                    raise wa.ExperimentError("approximate query differs from original complete record")
                            if cell is None:
                                # Failed old all-chain cells remain evidence, not
                                # complete native-window sources.
                                if cell_dir.exists() and not (cell_dir / ap.MANIFEST).exists():
                                    pr.archive_partial(cell_dir)
                            row = ap.run(cell_dir, query, target, long_tool, part, args, primary_work=prepared_workspace is not None,
                                **({"tool_transition": report["execution_tool_transition"]} if execution_tool is not None else {}))
                            merger._add(Path(row["path"]), row["sha256"], [name], "approximate",
                                part_index=part["part_index"], validator=lambda raw: ap.validate_row(raw, name, queries[name]["length"], part))
                            if cell is not None:cache.reused["long_cells"] += 1
                            cache.save_cell(row); report["parts"].append(row)
                            wa.write_json(root / "proactive-candidate.json", report)
                            continue
                        if execution_tool is not None:
                            raise wa.ExperimentError("cross-tool continuation cannot adopt a legacy recovered long cell")
                        if cell is not None:
                            if (cell.get("query") != name or cell.get("part_index") != part["part_index"]
                                    or cell.get("directory") != str(cell_dir)
                                    or wa.sha256(rp.regular_under(cell_dir / "guidance.json", root)) != cell["guidance_sha256"]):
                                raise wa.ExperimentError("cached long-query cell identity changed")
                            if cell["status"] == "no_candidates_in_original_part":
                                pub.check_empty(cell, part, group, report, root)
                                add_empty_cell(merger, cell_dir, pr.read_json(cell_dir / "guidance.json"), name, part)
                            else:
                                require_bundle()
                                proof = rp.check_leaf(cell["publication"], cell_dir, part, report, bundle, sr.validate_row,
                                                      eligibility="proactive_query_length")
                                pair = proof["paired_paths"]
                                if pair != cell["pair"]:
                                    raise wa.ExperimentError("cached long-query pair changed")
                                if approximate:
                                    merger._add(Path(pair["path"]), pair["sha256"], [name], "legacy_recovered",
                                        part_index=part["part_index"], validator=lambda raw: sr.validate_row(raw, queries, target.records, {name}, "native"))
                                else:
                                    merger.add_recovered(pair["public_path"], pair["public_sha256"], name, part["part_index"],
                                        validator, native_evaluated={"path": pair["path"], "sha256": pair["sha256"]})
                            cache.reused["long_cells"] += 1
                            report["parts"].append(cell)
                            wa.write_json(root / "proactive-candidate.json", report)
                            continue
                        if query is None:
                            query = cache.store(Path(group["path"]), directory / "query.bases", f"query-store:{number}")
                            if query.identity["sha256"] != group["sha256"] or list(query.records) != [name]:
                                raise wa.ExperimentError("long query differs from original routed record")
                        pr.archive_partial(cell_dir)
                        options = argparse.Namespace(target=args.target, query=Path(group["path"]),
                            out=directory / f"part-{part['part_index']:04d}", minimap2=mm, preset="asm10",
                            core_bases=plan["window_policy"]["core_bases"], context_bases=plan["window_policy"]["context_bases"],
                            guide_slack=min(1000, plan["window_policy"]["context_bases"]), threads=args.threads,
                            timeout=args.timeout, memory_gib=args.memory_gib, require_full_query_coverage=False,
                            index_context=part, allow_empty_index_part=True, window_candidate_policy="all_chains_pool",
                            recover_path_scores=True, native_state_bundle=Path(bundle["manifest_path"]).parent)
                        result = ga.experiment(options, shared_target=target, shared_query=query)
                        publication = None
                        if result["status"] == "no_candidates_in_original_part":
                            pair = add_empty_cell(merger, options.out, result, name, part)
                        else:
                            state = result["native_recovery"]
                            validator = lambda raw: sr.validate_row(raw, queries, target.records, {name}, "risk")
                            merger.add_recovered(options.out / "guided.experimental.paf", result["output_sha256"],
                                name, part["part_index"], validator, native_evaluated={"path": state["native_evaluated_paf"],
                                    "sha256": state["native_evaluated_sha256"]})
                            pair = merger.evaluated_cells[(part["part_index"], name)]
                            publication = pub.capture_guided(name, part, options.out, result, pair,
                                query_sha256=catalog.source_sha256, reference_sha256=target.identity["sha256"], bundle=bundle)
                        report["parts"].append({"query": name, "part_index": part["part_index"],
                            "status": result["status"], "directory": str(options.out), "pair": pair,
                            "guidance_sha256": wa.sha256(options.out / "guidance.json"), "publication": publication})
                        cache.save_cell(report["parts"][-1])
                        wa.write_json(root / "proactive-candidate.json", report)
                    if approximate and any(r.get("kind") == ap.POLICY for r in report["parts"] if r["query"] == name):
                        sources = [(r["path"], r["sha256"]) for r in merger.sources if r["queries"] == [name]]
                        screened = ap.screen_group(directory, name, queries[name]["length"], sources, assignment_coverage=assignment_limits.assignment_coverage,
                            assignment_policy=oc.pilot.quality.assignment_policy_of(assignment_limits),
                            index_part_count=len(index["parts"]),
                            reference_bases=sum(r["length"] for p in index["parts"] for r in p["records"]))
                        report["projection_screening"].append(screened)
                        wa.write_json(root / "proactive-candidate.json", report)
                        if not screened["approved"]:
                            started_review = time.monotonic()
                            reviewed = ap.native_review(directory, group, review_index, long_tool, args, seconds=review_remaining,
                                primary_work=prepared_workspace is not None)
                            review_remaining -= time.monotonic() - started_review
                            report["native_reviews"].append(reviewed)
                            report["discarded_projection_screening"].append(report["projection_screening"].pop())
                finally:
                    if query is not None:
                        query.close()
            if approximate and report["native_reviews"]:
                # Replace every cell of a reviewed query, not append competing
                # baseline rows to its candidate. Preserve original source order.
                reviews = {r["query"]: r for r in report["native_reviews"]}
                sources = list(merger.sources)
                pr.archive_partial(root / "reviewed-cells")
                selected = nf.CellMerger(root / "reviewed-cells", queries, target.records, index["parts"])
                inserted = set()
                for source in sources:
                    reviewed_names = set(source["queries"]) & reviews.keys()
                    if reviewed_names:
                        if len(source["queries"]) != 1:
                            raise wa.ExperimentError("quality review cannot replace part of an opaque ordinary group")
                        name = source["queries"][0]
                        if name not in inserted:
                            selected.add_native(reviews[name]["native"], [name]); inserted.add(name)
                        continue
                    part_index = source["parts"][0] if len(source["parts"]) == 1 else None
                    selected._add(Path(source["path"]), source["sha256"], source["queries"], source["route"], part_index=part_index)
                merger = selected
            catalog.require_unchanged()
            if not target.unchanged() or not nf.identity_unchanged(Path(mm), tool):
                raise wa.ExperimentError("original source/tool changed before assembly")
            output = root / "reference.candidate.experimental.paf"
            private = root / "reference.native-evaluated.experimental.paf"
            pr.archive_partial(output)
            pr.archive_partial(private)
            report["combination"] = merger.finish(output)
            if not approximate:
                report["native_evaluation_combination"] = merger.finish(private, native_evaluated=True)
            report.update(status="proactive_candidate_complete", output_path=str(output), output_sha256=wa.sha256(output),
                private_path=None if approximate else str(private), private_sha256=None if approximate else wa.sha256(private), original_inputs_unchanged=True,
                native_row_bytes_preserved=True, recovered_query_part_cells=report["combination"]["recovered_cells"],
                approximate_query_part_cells=sum(r.get("kind") == ap.POLICY and r["query"] not in {x["query"] for x in report.get("native_reviews", [])} for r in report["parts"]))
            if admit_output:
                report["admission"] = pub.admit(report, root, bundle=bundle,
                    **({"ordinary_catalog": catalog} if report.get("ordinary_adaptive") is not None else {}))
                current_bundle = nst.validate_bundle(Path(bundle["manifest_path"]).parent) if bundle is not None else None
                if bundle is not None and any(current_bundle[k] != bundle[k] for k in ("sha256", "manifest_sha256", "platform")):
                    raise wa.ExperimentError("native companion changed during proactive execution")
            catalog.require_unchanged()
            if not target.unchanged() or not nf.identity_unchanged(Path(mm), tool):
                raise wa.ExperimentError("source/tool changed during proactive admission")
            if execution_tool is not None:
                ott.verify_transition(report["execution_tool_transition"])
            if report.get("ordinary_adaptive") is not None:
                # Ephemeral scanner output, not a trusted-on-disk hash flag.
                # The adapter reuses it to avoid decoding the full input again.
                args._ordinary_catalog = catalog
            report["publication_admission"] = ("private_source_checked_not_published" if admit_output
                                                 else "awaiting_adapter_proactive_admission")
        finally:
            target.close()
    except BaseException as exc:
        report.update(status="refused_or_failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        wa.write_json(root / "proactive-candidate.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("target", "query", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--minimap2", default="minimap2")
    parser.add_argument("--native-state-bundle", type=Path)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=21600)
    parser.add_argument("--memory-gib", type=int, default=0)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    if not args.execute:
        print(json.dumps({"status": "plan_only", "production_ready": False, "result_published": False}))
        return 0
    try:
        report = experiment(args)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "refused_or_failed", "error": str(exc)}))
        return 2
    print(json.dumps({"status": report["status"], "result_published": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
