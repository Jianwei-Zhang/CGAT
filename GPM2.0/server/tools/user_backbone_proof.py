"""User-entry proof reader. Never accept this profile as a v4 selector receipt."""

import json
from pathlib import Path

from lgz_core.contract.step1_ledger import validate_step1_ledger, validate_step2_receipt
from backbone_entry import PRIMARY, entry, origin, verify
from lgz_core.common import read_tsv, stable_id
from lgz_core.q0_lineage import Q0Lineage
from lgz_core.stage_io import assignment_map, load_q_paths, source_catalog
from lgz_core.stage_metadata import published_stage_row, verify_donor_freeze
from lgz_step3 import build_final_path, load_locked_telomere_rules, verify_final_path
from run_orchestration import sha256_file
from runtime_verification import strict_verify, verify_sealed_file
from user_backbone_prepare import FREEZE, expected_rows
from workspace_layout import workspace_join

_COMPAT_PRODUCER_SHAS = {
    "user_backbone_prepare.py": frozenset({"3cd6d8d0a654aceece18876d95bbc458bc18f1bfb52ad889851013ef1f7b272a"}),
    "user_backbone_proof.py": frozenset({"5725941122b227c0d537d20d5721be506b7c94694c5bf75780bc1236f6c35972"}),
}


def validate_freeze(root, *, strict=None):
    verify(root)
    is_strict = strict_verify() if strict is None else bool(strict)
    path = lambda n: workspace_join(root, n)
    cfg = entry(root)
    proof = json.loads(path(FREEZE).read_bytes())
    recipe = read_tsv(path("metadata/grt_recipe.tsv"))[0]
    status = published_stage_row(root, "donor_freeze", recipe["donor_set_id"])
    ck = json.loads(path(status["checkpoint_relpath"]).read_bytes())
    if proof["schema"] != "lgz_q0_user_freeze_v1" or ck["freeze_sha256"] != stable_id(
        "freeze", proof, 64
    ):
        raise ValueError("Invalid user backbone freeze")
    names = (
        "user_backbone_prepare.py",
        "user_backbone_proof.py",
        "backbone_gap_policy.py",
        "backbone_input.py",
    )
    recorded = proof.get("producer_sha256")
    if not isinstance(recorded, dict) or set(recorded) != set(names) or any(
        recorded[n] not in ({sha256_file(Path(__file__).with_name(n))} | _COMPAT_PRODUCER_SHAS.get(n, frozenset()))
        for n in names
    ):
        raise ValueError("User backbone producer changed since freeze")
    output_stamps = ck.get("output_stamps") or {}
    for name, digest in proof["artifacts"].items():
        if not verify_sealed_file(
            path(name),
            digest,
            stamp=output_stamps.get(name),
            strict=is_strict,
            check_header=True,
            hasher=sha256_file,
        ):
            raise ValueError("Frozen backbone artifact changed: " + name)
    sources = source_catalog(root)
    rows = [
        r
        for r in read_tsv(path("metadata/grt_q_segments.tsv"))
        if r["q_version"] == "q0"
    ]
    expected = expected_rows(cfg["records"], sources, assignment_map(root))
    if expected != rows:
        raise ValueError("Backbone Q0 source mapping changed")
    order, _, _ = load_q_paths(root, "q0", rows, sources, verify_sequences=(True if is_strict else None))
    evidence = [
        r
        for r in read_tsv(path("metadata/grt_evidence_registry.tsv"))
        if r["stage"] == "q0_construction"
    ]
    if order != cfg["target_order"] or proof["evidence_sha256"] != stable_id(
        "evidence", evidence, 64
    ):
        raise ValueError("Backbone order or root evidence changed")
    if any(
        r["dataset_name"] not in cfg["donor_datasets"]
        for r in read_tsv(path("metadata/grt_donor_members.tsv"))
    ):
        raise ValueError("Unauthorized backbone donor")
    verify_donor_freeze(root, recipe, verify_fragments=is_strict)
    return proof


def check_structure(order, paths, cfg, q0):
    if order != cfg["target_order"]:
        raise ValueError("Backbone chromosome order changed")
    for name in order:
        end = 0
        for r in paths[name]:
            if r["segment_kind"] == "source" and r["dataset_name"] == PRIMARY:
                if (
                    r["contig_name"] != name
                    or r["orientation"] != "+"
                    or r["source_start"] <= end
                ):
                    raise ValueError(
                        "Backbone chromosome fused, reversed or reordered: " + name
                    )
                end = r["source_end"]
        if not end:
            raise ValueError("Backbone chromosome lost all declared sources: " + name)
        # Interior untouched junctions retain the exact original N span, not a normalized connector.
        parts = paths[name]

        def original(r):
            return r["segment_kind"] == "source" and r["dataset_name"] == PRIMARY

        for i, g in enumerate(parts):
            if g["segment_kind"] != "gap":
                continue
            left = parts[i - 1] if i else None
            right = parts[i + 1] if i + 1 < len(parts) else None
            if (left and not original(left)) or (right and not original(right)):
                continue
            a = left["source_end"] if left else 0
            b = right["source_start"] - 1 if right else len(q0[name])
            if b > a and q0[name].count("N", a, b) == b - a and g["length"] != b - a:
                raise ValueError("Retained input gap length changed")


def validate(root):
    from backbone_baseline import census
    from lgz_step3 import TERMINAL_FIELDS

    path = lambda n: workspace_join(root, n)
    proof = validate_freeze(root, strict=True)
    cfg = entry(root)
    direct = cfg["entry_mode"] == "C"
    rows = read_tsv(path("metadata/grt_q_segments.tsv"))
    sources = source_catalog(root)
    _, _, q0 = load_q_paths(root, "q0", rows, sources, verify_sequences=True)
    for version in ["q3"] if direct else ["q1", "q2", "q3"]:
        order, paths, seqs = load_q_paths(root, version, rows, sources, verify_sequences=True)
        check_structure(order, paths, cfg, q0)
    status = read_tsv(path("metadata/grt_stage_status.tsv"))
    contract = json.loads(
        (
            Path(__file__).resolve().parents[1] / "contracts/user_backbone_v6.json"
        ).read_bytes()
    )
    if (
        cfg["gap_policy"] != contract["gap_policy"]
        or [
            [r[k] for k in ("stage", "q_input_version", "q_output_version")]
            for r in status
        ]
        != contract["modes"][cfg["entry_mode"]]
    ):
        raise ValueError("Unexpected backbone policy or stage transitions")
    ev = [
        json.loads(line)
        for line in path("metadata/grt_events.jsonl").read_text().splitlines()
    ]
    for r in status:
        ck = published_stage_row(root, r["stage"], r["donor_set_id"])
        for k in ("input", "output"):
            if ck[f"q_{k}_sha256"] != sha256_file(
                path("grt/q/" + ck[f"q_{k}_version"] + ".fa")
            ):
                raise ValueError("Backbone checkpoint FASTA mismatch")
        data = json.loads(path(ck["checkpoint_relpath"]).read_bytes())
        if not direct and r["stage"] == "step1":
            validate_step1_ledger(root, data, ev, required=True)
        if not direct and r["stage"] == "step2":
            validate_step2_receipt(root, data, ev)
        for name, digest in data.get("output_hashes", {}).items():
            if sha256_file(path(name)) != digest:
                raise ValueError("Backbone stage evidence changed: " + name)
    final = json.loads(path("metadata/grt_final_path.json").read_bytes())
    verify_final_path(final, seqs, sources)
    if final != {
        **build_final_path(order, paths, seqs, ev, Q0Lineage(rows)),
        **origin(root),
    }:
        raise ValueError("Backbone final path lost lineage")
    if not direct:
        from lgz_core.stage_io import json_hash

        finalized = json.loads(path("grt/checkpoints/finalize.json").read_bytes())
        if finalized["fingerprint_payload"]["events_sha256"] != json_hash(ev):
            raise ValueError("Backbone repair event ledger differs from finalization")
    if direct:
        term = read_tsv(path("grt/evidence/step3/terminal_status.tsv"), TERMINAL_FIELDS)
        measured = [
            {k: str(v) for k, v in r.items()}
            for r in census(seqs, load_locked_telomere_rules(root))
        ]
        if term != measured or ev or seqs != q0:
            raise ValueError("Direct handoff is not the measured input backbone")
    from backbone_comparison import validate_index
    from runtime_verification import strict_audit

    with strict_audit():
        validate_index(root)
    cards = read_tsv(path("metadata/grt_used_contigs.tsv"))
    reg = read_tsv(path("metadata/grt_evidence_registry.tsv"))
    for r in reg:
        for field, sha in (
            ("raw_artifact_relpath", "raw_artifact_sha256"),
            ("query_artifact_relpath", "query_sha256"),
            ("target_artifact_relpath", "target_sha256"),
        ):
            if bool(r[field]) != bool(r[sha]) or (
                r[field] and sha256_file(path(r[field])) != r[sha]
            ):
                raise ValueError(
                    "Backbone evidence artifact changed: " + r["evidence_id"]
                )
    evidence = {r["evidence_id"] for r in reg}
    if len(evidence) != len(reg):
        raise ValueError("Duplicate evidence ID")
    by_key = {(r["dataset_name"], r["contig_name"], r["target_chr"]): r for r in cards}
    if len(by_key) != len(cards):
        raise ValueError("Duplicate source card")
    expected_keys = {}
    for c in final["chromosomes"]:
        for s in c["segments"]:
            if s["source"]:
                src = s["source"]
                key = src["dataset"], src["contig"], c["chr"]
                expected_keys.setdefault(key, set()).add(s["segment_id"])
                if not set(s["evidence_ids"]) <= evidence:
                    raise ValueError("Dangling Final Path evidence")
    if expected_keys.keys() != by_key.keys():
        raise ValueError("Incomplete Final Path source cards")
    for key, ids in expected_keys.items():
        r = by_key[key]
        if set(json.loads(r["final_path_segment_ids_json"])) != ids or any(
            not set(json.loads(r[col])) <= evidence
            for col in ("ref_evidence_ids_json", "pairwise_evidence_ids_json")
        ):
            raise ValueError("Incomplete source card evidence links")
    return dict(
        workflow="gpm_grt_precomputed_v2",
        schema_version="6",
        q0_sha256=proof["artifacts"]["grt/q/q0.fa"],
        q4_sha256=sha256_file(path("grt/q/q3.fa")),
        entry_mode=cfg["entry_mode"],
        reference_mode=cfg["reference_mode"],
    )
