"""Publish declared Q0 paths and freeze only explicitly supplied donor assemblies."""

import json
from pathlib import Path

from backbone_entry import ENTRY, PRIMARY, entry, verify
from backbone_gap_policy import spans
from lgz_core.common import (
    CHR_ASSIGNMENT_FIELDS,
    EVIDENCE_FIELDS,
    MIN_DONOR_LENGTH,
    MIN_TELOMERE_BP,
    Q_SEGMENT_FIELDS,
    canonical_json,
    donor_fragment_rows,
    read_tsv,
    sequence_chunks,
    sha256_ascii,
    sha256_bytes,
    stable_id,
    write_fasta,
    write_fasta_and_sha256,
)
from runtime_verification import file_stat_stamp, verify_sealed_file
from lgz_core.donor_assignment_policy import (
    AssignmentPolicy,
    locality_pins,
    prepare_binding,
    snapshot,
)
from lgz_core.stage_io import (
    assignment_map,
    atomic_write_json,
    atomic_write_tsv,
    source_catalog,
)
from lgz_core.stage_replay import source_assignment
from lgz_prepare_inputs import build_telomere_rules, has_telomere_signal
from run_orchestration import sha256_file
from workspace_layout import workspace_join

FREEZE = "metadata/grt_q0_freeze.json"
SELECT = "metadata/grt_q0_selection.json"
_IUPAC_BASES = frozenset("ACGTRYSWKMBDHVN")


def _sequence_stats(sequence):
    """Stream base validity and N count without materializing huge chromosomes."""
    n_count = 0
    valid_alphabet = True
    for block in sequence_chunks(sequence, 0, len(sequence)):
        n_count += block.count("N")
        if valid_alphabet and not set(block) <= _IUPAC_BASES:
            valid_alphabet = False
    return (len(sequence) > n_count and valid_alphabet), n_count


def expected_rows(records, seqs, assigned):
    rows = []
    for r in records:
        chrom = r["id"]
        sequence = seqs[PRIMARY, chrom]
        if (len(sequence), sha256_ascii(sequence)) != (
            r["length"],
            r["sha256"],
        ):
            raise ValueError(f"Backbone source changed: {chrom}")
        for kind, lo, hi in spans(sequence):
            sid = stable_id("ub-" + kind, [PRIMARY, chrom, r["sha256"], lo, hi])
            row = dict.fromkeys(Q_SEGMENT_FIELDS, "")
            row.update(
                q_version="q0",
                chr=chrom,
                segment_id=sid,
                segment_kind=kind,
                q_start=str(lo + 1),
                q_end=str(hi),
                evidence_ids_json="[]",
            )
            if kind == "source":
                card = source_assignment(
                    assigned,
                    dict(source_dataset=PRIMARY, source_contig=chrom, chr=chrom),
                )[2]
                row.update(
                    dataset_name=PRIMARY,
                    contig_name=chrom,
                    orientation="+",
                    source_start=str(lo + 1),
                    source_end=str(hi),
                    source_card_key=card,
                    evidence_ids_json=canonical_json([stable_id("ev-ub", sid)]),
                )
            rows.append(row)
    return rows


def prepare(root):
    from user_backbone_proof import validate_freeze

    path = lambda name: workspace_join(root, name)
    if path(FREEZE).exists():
        validate_freeze(root)
        return
    verify(root)
    cfg = entry(root)
    table_specs = json.loads(
        (
            Path(__file__).resolve().parents[1] / "contracts/grt_precomputed_v2.json"
        ).read_bytes()
    )["tables"]
    for key, fields in {
        "contig_quality": "dataset_name contig_name length_bp n_fraction qv craq reads_qc_pass",
        "telomere_rules": "rule_id motif chromosome_min_repeat donor_min_repeat min_telomere_bp source provenance",
    }.items():
        table_specs[f"metadata/grt_{key}.tsv"] = {"header": fields.split()}

    def table(name, rows):
        rel = f"metadata/grt_{name}.tsv"
        atomic_write_tsv(path(rel), table_specs[rel]["header"], rows)
        return rel

    assembly_seal = json.loads(path(".runtime/backbone/assemblies.json").read_bytes())
    known_hashes: dict[str, str] = {}
    for name, digest in assembly_seal.items():
        if not verify_sealed_file(path(name), digest, check_header=True, hasher=sha256_file):
            raise ValueError(
                "Prepared assembly or index changed before Q0 freeze: " + name
            )
        known_hashes[name] = digest
    datasets = read_tsv(path("metadata/datasets.tsv"))
    if [r["dataset_name"] for r in datasets] != [PRIMARY, *cfg["donor_datasets"]]:
        raise ValueError("Backbone dataset inventory mismatch")
    launch = path(".run_all/launch.json")
    if launch.is_file():
        receipt = json.loads(launch.read_bytes())
        for group in receipt["options"].get("--ds", []):
            # Original inputs are required until the first successful freeze, not for resume thereafter.
            if sha256_file(Path(group[-1])) != receipt["science_sha256"][group[-1]]:
                raise ValueError("Explicit donor changed before freeze")
    seqs = source_catalog(root)
    rows = expected_rows(cfg["records"], seqs, assignment_map(root))
    targets = [(name, seqs[PRIMARY, name]) for name in cfg["target_order"]]
    q0 = "grt/q/q0.fa"
    qsha = write_fasta_and_sha256(path(q0), targets)
    known_hashes[q0] = qsha
    artifacts = [
        q0,
        ENTRY,
        SELECT,
        "metadata/datasets.tsv",
        "metadata/reference.tsv",
        "metadata/source_seq_locator.tsv",
        "metadata/chr_assignments.tsv",
        "metadata/track_member_orders.tsv",
    ]
    artifacts.extend(assembly_seal)
    artifacts.append(".runtime/backbone/assemblies.json")
    artifacts.extend(
        r["fasta_relpath"] for r in read_tsv(path("metadata/source_seq_locator.tsv"))
    )
    artifacts.extend(
        r["fasta_relpath"] for r in read_tsv(path("metadata/reference.tsv"))
    )
    for ds in datasets:
        for name in ("result.paf", "tool_version.txt"):
            artifacts.append("runs/" + ds["dataset_name"] + "_vs_ref/" + name)
        for name in ("command.sh", "result.alignment.json"):
            rel = "runs/" + ds["dataset_name"] + "_vs_ref/" + name
            if path(rel).is_file():
                artifacts.append(rel)
    if path("metadata/prepare_options.tsv").is_file():
        artifacts.append("metadata/prepare_options.tsv")
    atomic_write_json(
        path(SELECT),
        dict(
            schema="lgz_q0_user_backbone_v1",
            producer="user_fasta_v1",
            entry_sha256=sha256_file(path(ENTRY)),
            target_order=cfg["target_order"],
        ),
    )
    rules = build_telomere_rules(root)
    artifacts.append(
        table(
            "telomere_rules",
            [
                {
                    **r,
                    "min_telomere_bp": MIN_TELOMERE_BP,
                    "provenance": r.get("provenance", "[]"),
                }
                for r in rules
            ],
        )
    )
    roles, quality, sets, members, fragments = [], [], [], [], []
    for (ds, c), seq in seqs.items():
        target = ds == PRIMARY
        valid, n_count = _sequence_stats(seq)
        donor = not target and valid and len(seq) >= MIN_DONOR_LENGTH
        tel = not target and valid and has_telomere_signal(seq, rules)
        roles.append(
            dict(
                dataset_name=ds,
                contig_name=c,
                q_eligible=str(target).lower(),
                donor_eligible=str(donor).lower(),
                tel_donor_eligible=str(tel).lower(),
                q_rejection_reason="" if target else "explicit_donor",
                donor_rejection_reason=""
                if donor
                else "backbone_target"
                if target
                else "length_or_sequence",
                tel_rejection_reason=""
                if tel
                else "backbone_target"
                if target
                else "no_signal_or_invalid",
            )
        )
        quality.append(
            dict(
                dataset_name=ds,
                contig_name=c,
                length_bp=len(seq),
                n_fraction=n_count / len(seq),
                qv="",
                craq="",
                reads_qc_pass="true",
            )
        )
    artifacts.extend([table("contig_roles", roles), table("contig_quality", quality)])
    for kind, flag in [
        ("ordinary", "donor_eligible"),
        ("telomere", "tel_donor_eligible"),
    ]:
        selected = sorted(
            (r["dataset_name"], r["contig_name"]) for r in roles if r[flag] == "true"
        )
        ids = [(ds, c, sha256_ascii(seqs[ds, c])) for ds, c in selected]
        sid = stable_id("d0" if kind == "ordinary" else "dtel", [kind, ids])
        part = []
        for ds, c, sha in ids:
            mid = stable_id("member", [ds, c, sha])
            part.append(
                dict(
                    donor_set_id=sid,
                    member_id=mid,
                    dataset_name=ds,
                    contig_name=c,
                    source_start=1,
                    source_end=len(seqs[ds, c]),
                    orientation="+",
                    fasta_record_name="grt_" + mid,
                    sequence_sha256=sha,
                )
            )
        fa = "grt/donors/" + sid + ".fa"
        mf = "grt/donors/" + sid + ".manifest.tsv"
        fa_sha = write_fasta_and_sha256(
            path(fa),
            [
                (r["fasta_record_name"], seqs[r["dataset_name"], r["contig_name"]])
                for r in part
            ],
        )
        known_hashes[fa] = fa_sha
        members.extend(part)
        atomic_write_tsv(
            path(mf), table_specs["metadata/grt_donor_members.tsv"]["header"], part
        )
        sets.append(
            dict(
                donor_set_id=sid,
                donor_kind=kind,
                manifest_relpath=mf,
                fasta_relpath=fa,
                fasta_sha256=fa_sha,
                member_count=len(part),
            )
        )
        artifacts.extend([fa, mf])
        if kind == "ordinary":
            fragments = donor_fragment_rows(sid, part, seqs)
    artifacts.extend(
        [
            table("donor_sets", sets),
            table("donor_members", members),
            table("donor_fragments", fragments),
        ]
    )
    recipe = dict(
        recipe_id=stable_id("ub-recipe", [sha256_file(path(ENTRY)), sets, qsha]),
        primary_dataset=PRIMARY,
        support_datasets_json=canonical_json(cfg["donor_datasets"]),
        reads_qc_enabled="false",
        donor_set_id=sets[0]["donor_set_id"],
        tel_donor_set_id=sets[1]["donor_set_id"],
        q0_relpath=q0,
        final_q_relpath="grt/q/q3.fa",
    )
    artifacts.append(table("recipe", [recipe]))
    table("q_segments", rows)
    query_sha = known_hashes.get(datasets[0]["fasta_relpath"]) or sha256_file(path(datasets[0]["fasta_relpath"]))
    selection_sha = sha256_file(path(SELECT))
    evidence = []
    for r in rows:
        if r["segment_kind"] != "source":
            continue
        item = dict.fromkeys(EVIDENCE_FIELDS, "")
        item.update(
            evidence_id=json.loads(r["evidence_ids_json"])[0],
            stage="q0_construction",
            evidence_type="user_backbone_source",
            status="accepted",
            q_version="q0",
            q_source_sha256=qsha,
            query_artifact_relpath=datasets[0]["fasta_relpath"],
            query_sha256=query_sha,
            source_dataset=PRIMARY,
            source_contig=r["chr"],
            source_start=r["source_start"],
            source_end=r["source_end"],
            orientation="+",
            target_chr=r["chr"],
            tool="user_fasta_v1",
            tool_version="1",
            parameters_json="{}",
            raw_artifact_relpath=SELECT,
            raw_artifact_sha256=selection_sha,
            coordinate_system="app_1_based_closed",
            projection_status="native",
        )
        evidence.append(item)
    table("evidence_registry", evidence)
    table(
        "tool_versions",
        [
            dict(
                tool="user_fasta_v1", version="1", executable="user_backbone_prepare.py"
            )
        ],
    )
    generators = {
        n: sha256_file(Path(__file__).with_name(n))
        for n in (
            "user_backbone_prepare.py",
            "user_backbone_proof.py",
            "backbone_gap_policy.py",
            "backbone_input.py",
        )
    }
    sorted_artifacts = sorted(set(artifacts))
    freeze_artifacts = {
        name: known_hashes[name] if name in known_hashes else sha256_file(path(name))
        for name in sorted_artifacts
    }
    output_stamps = {name: file_stat_stamp(path(name)) for name in sorted_artifacts}
    freeze = dict(
        producer_sha256=generators,
        schema="lgz_q0_user_freeze_v1",
        artifacts=freeze_artifacts,
        evidence_sha256=stable_id("evidence", evidence, 64),
    )
    donor_freeze_cp = dict(
        stage="donor_freeze",
        status="success",
        recipe_id=recipe["recipe_id"],
        freeze_sha256=stable_id("freeze", freeze, 64),
        q0_sha256=qsha,
        output_stamps=output_stamps,
    )
    if cfg["entry_mode"] == "B" and cfg["donor_datasets"]:
        options_path = path("metadata/prepare_options.tsv")
        options = (
            {r["key"]: r["value"] for r in read_tsv(options_path, ["key", "value"])}
            if options_path.is_file()
            else {}
        )
        pins = locality_pins(options)
        assignments = read_tsv(path("metadata/chr_assignments.tsv"), CHR_ASSIGNMENT_FIELDS)
        lengths = {k: len(v) for k, v in seqs.items()}
        axes = sorted(cfg["target_order"])
        policy = AssignmentPolicy(snapshot(assignments, lengths, axes))
        input_identity = []
        input_stamps = {}
        seen_inputs = set()
        for rel in sorted_artifacts:
            file_path = path(rel)
            if not file_path.is_file():
                continue
            label = file_path.relative_to(root).as_posix() if file_path.is_relative_to(root) else rel
            if label in seen_inputs:
                continue
            seen_inputs.add(label)
            input_identity.append({"path": label, "sha256": freeze_artifacts[rel]})
            input_stamps[label] = output_stamps[rel]
        donor_freeze_cp["input_stamps"] = input_stamps
        donor_freeze_cp["fingerprint_payload"] = {
            "assignment_policy": prepare_binding(policy, axes, pins),
            **({"locality_policy": pins} if pins else {}),
            "inputs": input_identity,
            "repair_matrix_manifest_sha256": None,
        }
    ck = "grt/checkpoints/donor_freeze.json"
    atomic_write_json(path(ck), donor_freeze_cp)
    table(
        "stage_status",
        [
            dict(
                stage="donor_freeze",
                q_input_version="q0",
                q_output_version="q0",
                q_input_sha256=qsha,
                q_output_sha256=qsha,
                donor_set_id=recipe["donor_set_id"],
                status="success",
                checkpoint_relpath=ck,
                checkpoint_sha256=sha256_file(path(ck)),
            )
        ],
    )
    atomic_write_json(path(FREEZE), freeze)
    validate_freeze(root)
