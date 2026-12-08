"""Schema-6 orchestration of the unchanged LGZ repair primitives (explicit donors only)."""

import argparse
import json
from pathlib import Path

import lgz_step3 as three
from backbone_entry import PRIMARY, entry, origin
from backbone_gap_policy import spans
from lgz_core import repair_runtime as rt
from lgz_core import step1_engine as one
from lgz_core import step2_engine as two
from lgz_core.common import executable_identity, read_tsv, stable_id
from lgz_core.q0_lineage import Q0Lineage
from lgz_core.q0_sources import Interval, SourceKey
from lgz_core.source_intervals import SourceAuthorization
from lgz_core.stage_io import assignment_map, load_assignment_policy, load_q_paths, read_single, source_catalog
from lgz_core.stage_metadata import published_stage_row, verify_donor_freeze
from lgz_core.contract.step1_ledger import validate_step1_ledger, validate_step2_receipt
from lgz_step3 import (
    ATTEMPT_FIELDS,
    EVIDENCE_FIELDS,
    Q_SEGMENT_FIELDS,
    STAGE_FIELDS,
    TOOL_FIELDS,
    USAGE_FIELDS,
    atomic_write_json,
    atomic_write_jsonl,
    atomic_write_tsv,
    build_final_path,
    reconcile_terminal_supersession,
    sha256_file,
    stage_status_row,
    verify_final_path,
    write_finalize_checkpoint,
)
from project_minimap import project_policy
from user_backbone_proof import check_structure, validate_freeze
from workspace_layout import workspace_join


def reference_placements(root, cfg, sources):
    """Index real (source, interval) geometry; no inferred identity alignments."""
    from lgz_core.q0_backbone_prepare import _trusted_hit
    from lgz_core.reference_rows import ReferenceRows

    files, rows = {}, {}
    for ds in [PRIMARY, *cfg["donor_datasets"]]:
        path = workspace_join(root, f"runs/{ds}_vs_ref/result.paf")
        files[ds] = path
        index = rows[ds] = {}
        with path.open("rb") as stream:
            offset = 0
            for line in stream:
                fields = line.split()
                name = fields[0].decode()
                chrom = fields[5].decode()
                if int(fields[1]) != len(sources[ds, name]) or int(fields[6]) != len(
                    sources[PRIMARY, chrom]
                ):
                    raise ValueError(
                        "Working-axis PAF does not match the source catalog"
                    )
                if _trusted_hit(int(fields[11]), b"\tzw:Z:gpm_window_" in line):
                    index.setdefault(name, []).append(
                        [int(fields[2]), int(fields[3]), offset]
                    )
                offset += len(line)
    return ReferenceRows(files, rows)


def repair(root, stage, opts):
    path = lambda n: workspace_join(root, n)
    cfg = entry(root)
    if cfg["entry_mode"] != "B" or not cfg["donor_datasets"]:
        raise ValueError("LGZ requires explicit donors")
    frozen = validate_freeze(root)
    sources = source_catalog(root)
    recipe = read_single(path("metadata/grt_recipe.tsv"))
    donor, members, _ = verify_donor_freeze(root, recipe)
    if stage >= 2:
        row = published_stage_row(root, "step1", recipe["donor_set_id"])
        validate_step1_ledger(root, json.loads(path(row["checkpoint_relpath"]).read_bytes()), required=True)
    if stage == 3:
        row = published_stage_row(root, "step2", recipe["donor_set_id"])
        validate_step2_receipt(root, json.loads(path(row["checkpoint_relpath"]).read_bytes()))
    all_members = read_tsv(path("metadata/grt_donor_members.tsv"))
    lengths = {SourceKey(*k): len(seq) for k, seq in sources.items()}
    freeze_row = published_stage_row(root, "donor_freeze", recipe["donor_set_id"])
    freeze_cp = json.loads(path(freeze_row["checkpoint_relpath"]).read_bytes())
    policy = None
    if freeze_cp.get("fingerprint_payload", {}).get("assignment_policy") is not None:
        frozen_compat = {
            "sources": [
                {"source": {"dataset": ds, "contig": c}, "length": len(seq)}
                for (ds, c), seq in sources.items()
            ]
        }
        policy = load_assignment_policy(root, frozen_compat, f"step{stage}", sources)
    auth = SourceAuthorization(
        lengths,
        {
            (m["donor_set_id"], m["member_id"]): (
                SourceKey(m["dataset_name"], m["contig_name"]),
                Interval(int(m["source_start"]) - 1, int(m["source_end"])),
            )
            for m in all_members
        },
        {
            SourceKey(*k): tuple(
                Interval(a, b) for kind, a, b in spans(seq) if kind == "source"
            )
            for k, seq in sources.items()
        },
        fingerprint=stable_id("ub-auth", [frozen, sha256_file(Path(__file__))]),
        reference_placements=reference_placements(root, cfg, sources),
        chromosomes=cfg["target_order"],
        q0_intervals={
            k: [Interval(0, n)] for k, n in lengths.items() if k.dataset == PRIMARY
        },
    )
    auth.assignment_policy = policy
    assign = assignment_map(root)
    tools = {
        name: executable_identity(name)
        for name in ("nucmer", "delta-filter", "show-coords")
    }
    mm = {**executable_identity("minimap2"), **project_policy(root)}
    threads = opts.threads
    rows = read_tsv(path("metadata/grt_q_segments.tsv"))
    ver = {1: "q0", 2: "q1", 3: "q2"}[stage]
    rows = [r for r in rows if r["q_version"] == ver]
    order, paths, records = load_q_paths(root, ver, rows, sources)
    auth.validate_paths(paths)
    run = stable_id(
        "ub-repair", [recipe["recipe_id"], auth.fingerprint, one.ENGINE_SHA256]
    )
    tail = [assign, sources]
    qs = frozen["artifacts"]["grt/q/q0.fa"]
    if stage == 1:
        result, _ = one.run_step1(
            root,
            run,
            order,
            paths,
            records,
            rows,
            donor,
            members,
            *tail,
            [],
            tools,
            mm,
            threads,
            opts.repair_mode,
            opts.step1_mummer_scope,
            opts.execution_profile,
            source_authorization=auth,
            frozen_q0_digest=qs,
        )
        rt.publish_repair_metadata(root, [result], tools, mm)
    elif stage == 2:
        first = two.completed_stage_result(
            root,
            "step1",
            consumed_outputs=("grt/q/q1.fa",),
            source_authorization=auth.fingerprint,
        )
        if (
            first["q_input_sha256"],
            first["target_sha256"],
            first["engine_sha256"],
        ) != (qs, donor["fasta_sha256"], one.ENGINE_SHA256):
            raise ValueError("Stale Step1 handoff")
        result, _ = two.run_step2(
            root,
            run,
            order,
            paths,
            records,
            rows,
            donor,
            members,
            *tail,
            PRIMARY,
            first["accepted_intervals"],
            tools,
            mm,
            threads,
            opts.repair_mode,
            refill_max_length=opts.refill_max_length,
            mummer_scope=opts.step2_mummer_scope,
            execution_profile=opts.execution_profile,
            source_authorization=auth,
        )
        two.reconcile_step1_events_with_step2(first, result)
        rt.publish_repair_metadata(root, [first, result], tools, mm)
    else:
        q2sha = three.published_q2_input(root, recipe["donor_set_id"], auth, rows)
        tel, tm = three.load_telomere_donors(root, recipe)
        result, _ = three.run_step3(
            root,
            run,
            order,
            paths,
            records,
            rows,
            tel,
            tm,
            assign,
            sources,
            three.load_locked_telomere_rules(root),
            tools,
            mm,
            threads,
            source_authorization=auth,
            q2_sha256=q2sha,
        )
        publish_final(root, result, sources, tools, mm, q2_records=records)
    order, paths, _ = load_q_paths(root, f"q{stage}", result["q_rows"], sources)
    check_structure(
        order, paths, cfg, {n: sources[PRIMARY, n] for n in cfg["target_order"]}
    )


def publish_final(
    server_dir: Path,
    result: dict[str, object],
    sources: dict[tuple[str, str], str],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    *,
    q2_records: dict[str, str],
) -> dict[str, object]:
    metadata = workspace_join(server_dir, "metadata")
    q_rows: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_q_segments.tsv", Q_SEGMENT_FIELDS)
        if row["q_version"] != "q3"
    ]
    q_rows.extend(result["q_rows"])
    evidence_rows: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS)
        if row["stage"] != "step3"
    ]
    evidence_rows.extend(result["evidence_rows"])
    usage_rows: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_donor_usage.tsv", USAGE_FIELDS)
        if row["stage"] != "step3"
    ]
    usage_rows.extend(result["usage_rows"])
    events: list[dict[str, object]] = [
        json.loads(line)
        for line in (metadata / "grt_events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    events = [row for row in events if row["stage"] != "step3"]
    events.extend(result["events"])
    attempts: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_gap_attempts.tsv", ATTEMPT_FIELDS)
        if row["stage"] != "step3"
    ]
    attempts.extend(result["attempts"])
    stage_rows: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS)
        if row["stage"] not in {"step3", "finalize"}
    ]
    extra = {
        "step3_" + key.replace("-", "_"): value
        for key, value in {**tools, "minimap2": minimap}.items()
    }
    tool_rows = [
        r
        for r in read_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS)
        if r["tool"] not in extra
    ]
    tool_rows.extend(
        {"tool": k, "version": v["version"], "executable": v["resolved"]}
        for k, v in extra.items()
    )
    q3_rows = [row for row in q_rows if row["q_version"] == "q3"]
    chromosome_order, q3_paths, q3_records = load_q_paths(
        server_dir, "q3", q3_rows, sources
    )
    q2_rows = [row for row in q_rows if row["q_version"] == "q2"]
    reconcile_terminal_supersession(
        q2_records,
        q2_rows,
        q3_paths,
        events,
        evidence_rows,
        usage_rows,
    )
    q0_lineage = Q0Lineage(q_rows)
    final_path = build_final_path(
        chromosome_order, q3_paths, q3_records, events, q0_lineage
    )
    final_path.update(origin(server_dir))
    verify_final_path(final_path, q3_records, sources)

    atomic_write_tsv(metadata / "grt_q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
    atomic_write_tsv(
        metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS, evidence_rows
    )
    atomic_write_tsv(metadata / "grt_donor_usage.tsv", USAGE_FIELDS, usage_rows)
    atomic_write_jsonl(metadata / "grt_events.jsonl", events)
    atomic_write_tsv(metadata / "grt_gap_attempts.tsv", ATTEMPT_FIELDS, attempts)
    atomic_write_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS, tool_rows)
    atomic_write_json(metadata / "grt_final_path.json", final_path, pretty=True)
    verify_final_path(
        json.loads((metadata / "grt_final_path.json").read_text(encoding="utf-8")),
        q3_records,
        sources,
    )
    q3_sha256 = sha256_file(workspace_join(server_dir, "grt/q/q3.fa"))
    if q3_sha256 != result["q_output_sha256"]:
        raise ValueError("published Q3 FASTA differs from the completed Step3 result")
    finalize_checkpoint = write_finalize_checkpoint(
        server_dir,
        q3_sha256,
        sha256_file(metadata / "grt_final_path.json"),
        events,
        q3_rows,
    )
    stage_rows.append(stage_status_row(server_dir, result))
    stage_rows.append(
        {
            "stage": "finalize",
            "q_input_version": "q3",
            "q_input_sha256": q3_sha256,
            "q_output_version": "q3",
            "q_output_sha256": q3_sha256,
            "donor_set_id": "",
            "status": "success",
            "checkpoint_relpath": "grt/checkpoints/finalize.json",
            "checkpoint_sha256": sha256_file(finalize_checkpoint),
        }
    )
    atomic_write_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS, stage_rows)
    return final_path


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    rt.add_common_cli_arguments(p)
    p.add_argument("--stage", type=int, required=True, choices=(1, 2, 3))
    p.add_argument("--max-fill", type=int, dest="refill_max_length", default=1000000)
    p.add_argument("--step1-mummer-scope", choices=rt.MUMMER_SCOPES, default=rt.DEFAULT_STEP1_MUMMER_SCOPE)
    p.add_argument("--step2-mummer-scope", choices=rt.MUMMER_SCOPES, default=rt.DEFAULT_STEP2_MUMMER_SCOPE)
    args = p.parse_args()
    rt.validate_common_cli_arguments(args)
    repair(args.server_dir, args.stage, args)
