"""Direct, source-verified q0 → q3 handoff. No Step1, Step2 or Step3 repair."""

import json
import shutil

from backbone_entry import entry, origin
from lgz_core import repair_common as schema
from lgz_core.common import Q_SEGMENT_FIELDS, canonical_json, read_tsv
from lgz_core.q0_lineage import Q0Lineage
from lgz_core.stage_io import (
    atomic_write_json,
    atomic_write_jsonl,
    atomic_write_tsv,
    load_q_paths,
    q_rows_for_paths,
    source_catalog,
)
from lgz_step3 import (
    TERMINAL_FIELDS,
    build_final_path,
    load_locked_telomere_rules,
    terminal_signal,
    verify_final_path,
)
from run_orchestration import sha256_file
from runtime_verification import (
    load_donor_freeze_seal,
    read_stage_stamps,
    resolve_sealed_sha256,
    strict_verify,
    verify_sealed_file,
    write_stage_stamps,
)
from workspace_layout import workspace_join


def census(records, rules):
    for chrom, seq in records.items():
        for end in ("5prime", "3prime"):
            s = terminal_signal(seq, end, rules)
            yield dict(
                chr=chrom,
                terminal=end,
                q2_start=s["window_start"],
                q2_end=s["window_end"],
                initial_status="present" if s["present"] else "missing_telomere",
                final_status="already_present" if s["present"] else "unresolved",
                matched_rule_ids_json=canonical_json(s["matched_rule_ids"]),
                candidate_count=0,
                accepted_event_id="",
                reason="measured_input_backbone",
            )


def direct(root):
    from user_backbone_proof import validate_freeze

    validate_freeze(root)
    if entry(root)["entry_mode"] != "C":
        raise ValueError("Direct handoff requires no donors")
    path = lambda n: workspace_join(root, n)
    q0 = [
        r
        for r in read_tsv(path("metadata/grt_q_segments.tsv"))
        if r["q_version"] == "q0"
    ]
    sources = source_catalog(root)
    order, paths, records = load_q_paths(root, "q0", q0, sources)
    final = build_final_path(order, paths, records, [], Q0Lineage(q0))
    if strict_verify():
        verify_final_path(final, records, sources)
    final.update(origin(root))
    q3 = path("grt/q/q3.fa")
    stages = read_tsv(path("metadata/grt_stage_status.tsv"))
    if any(row["stage"] == "backbone_baseline" for row in stages):
        from lgz_core.stage_metadata import published_stage_row

        for stage in ("backbone_baseline", "finalize"):
            ck = published_stage_row(root, stage, "")
            ck_data = json.loads(path(ck["checkpoint_relpath"]).read_bytes())
            stamps = ck_data.get("output_stamps") or read_stage_stamps(
                root, stage, checkpoint_sha256=ck["checkpoint_sha256"], hasher=sha256_file
            )
            for name, sha in ck_data["output_hashes"].items():
                if not verify_sealed_file(
                    path(name), sha, stamp=stamps.get(name), check_header=True, hasher=sha256_file
                ):
                    raise ValueError("Committed direct handoff was modified: " + name)
        existing = [
            r
            for r in read_tsv(path("metadata/grt_q_segments.tsv"))
            if r["q_version"] == "q3"
        ]
        old_order, old_paths, old_records = load_q_paths(root, "q3", existing, sources)
        if old_order != order or old_paths != paths or old_records != records:
            raise ValueError("Committed direct Q3 no longer matches Q0")
        return
    q3.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path("grt/q/q0.fa"), q3)
    atomic_write_json(path("metadata/grt_final_path.json"), final, pretty=True)
    atomic_write_tsv(
        path("metadata/grt_q_segments.tsv"),
        Q_SEGMENT_FIELDS,
        [*q0, *q_rows_for_paths("q3", order, paths)],
    )
    for name, fields in [
        ("donor_usage", schema.USAGE_FIELDS),
        ("gap_attempts", schema.ATTEMPT_FIELDS),
        ("step1_strategies", schema.STRATEGY_FIELDS),
        ("step2_classifications", schema.CLASSIFICATION_FIELDS),
    ]:
        atomic_write_tsv(path("metadata/grt_" + name + ".tsv"), fields, [])
    atomic_write_jsonl(path("metadata/grt_events.jsonl"), [])
    term = "grt/evidence/step3/terminal_status.tsv"
    path(term).parent.mkdir(parents=True, exist_ok=True)
    atomic_write_tsv(
        path(term), TERMINAL_FIELDS, census(records, load_locked_telomere_rules(root))
    )
    rows = [
        r
        for r in read_tsv(path("metadata/grt_stage_status.tsv"))
        if r["stage"] == "donor_freeze"
    ]
    freeze_seal = load_donor_freeze_seal(root, hasher=sha256_file)
    digest = resolve_sealed_sha256(path("grt/q/q0.fa"), seal=freeze_seal, hasher=sha256_file)
    if strict_verify():
        digest = sha256_file(q3)
    output_hashes = {
        term: sha256_file(path(term)),
        "metadata/grt_final_path.json": sha256_file(path("metadata/grt_final_path.json")),
        "grt/q/q3.fa": digest,
    }
    for stage, before in [("backbone_baseline", "q0"), ("finalize", "q3")]:
        ck = f"grt/checkpoints/{stage}.json"
        atomic_write_json(
            path(ck),
            dict(
                stage=stage,
                status="success",
                output_hashes=output_hashes,
            ),
        )
        write_stage_stamps(
            root, stage, path(ck), list(output_hashes), hasher=sha256_file
        )
        rows.append(
            dict(
                stage=stage,
                q_input_version=before,
                q_output_version="q3",
                q_input_sha256=digest,
                q_output_sha256=digest,
                donor_set_id="",
                status="success",
                checkpoint_relpath=ck,
                checkpoint_sha256=sha256_file(path(ck)),
            )
        )
    atomic_write_tsv(path("metadata/grt_stage_status.tsv"), schema.STAGE_FIELDS, rows)
