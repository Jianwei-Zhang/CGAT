"""Apply the schema-6 eligibility fence to an already verified native proposal.

Never rewrite native evidence. Reconstruct the admitted path from original
sources after rejecting edits which touch short masks or unproven inner islands.
"""

import csv
import json
import tempfile
from dataclasses import fields
from pathlib import Path

from backbone_entry import origin
from backbone_gap_policy import MIN_GAP, POLICY
from refinement_bundle import _load_catalog
from refinement_path import Edit
from refinement_publication import prepare_publication
from run_orchestration import atomic_write_json, sha256_file
from workspace_layout import WorkspaceLayout, automatic_dir


def has_gap(fasta):
    tail = b""
    for line in fasta:
        if line.startswith(b">"):
            tail = b""
            continue
        data = tail + line.strip().upper()
        if b"N" * MIN_GAP in data:
            return True
        tail = data[len(data.rstrip(b"N")) :]
    return False


def binding(root):
    return dict(
        policy=POLICY, adapter_sha256=sha256_file(Path(__file__)), **origin(root)
    )


def classify(final):
    allowed = {
        g["gap_id"] for g in final["original_gaps"] if g["end"] - g["start"] >= MIN_GAP
    }
    ok = []
    rejected = []
    for edit in final["edits"]:
        if not set(edit["gap_ids"]) <= allowed or len(edit["gap_ids"]) != 1:
            rejected.append(
                dict(
                    gap_ids=edit["gap_ids"],
                    edit_id=edit["edit_id"],
                    reason="short_mask_or_unverified_joint_edit",
                )
            )
        else:
            ok.append(Edit(**{f.name: edit[f.name] for f in fields(Edit)}))
    return allowed, ok, rejected


def admit(root, result):
    layout = WorkspaceLayout.detect(root)
    original = Path(result["staging"])
    marker = (
        automatic_dir(root, result["tool"])
        / "02_jobs"
        / result["run_id"]
        / "invocation.json"
    )
    metadata = json.loads(marker.read_bytes())
    baseline = json.loads(layout.path("metadata/grt_final_path.json").read_bytes())
    # Build a new private projection; preserve the proposal and invocation even for zero edits.
    with tempfile.TemporaryDirectory(dir=original.parent) as tmp:
        tmp = Path(tmp)
        _, prov, final, rows, catalog = _load_catalog(root, result, tmp)
        allowed, ok, rejected = classify(final)
        with layout.path("metadata/source_seq_locator.tsv").open() as stream:
            for row in csv.DictReader(stream, delimiter="\t"):
                key = row["dataset_name"], row["seq_name"]
                if key not in catalog.sources:
                    catalog.register(
                        *key, layout.path(row["fasta_relpath"]), origin="lgz"
                    )
        for row in prov.get("trace_sources", []):
            key = row["dataset"], row["contig"]
            if key in catalog.sources:
                continue
            f = (
                layout.path(row["fasta_path"])
                if row["path_scope"] == "workspace"
                else Path(row["fasta_path"])
            )
            if sha256_file(f) != row["fasta_sha256"]:
                raise ValueError("Native source changed")
            catalog.register(*key, f, origin=row["origin"])
        execution = {**prov["execution"]}
        if rejected:
            execution["require_native_equality"] = False
        out = tmp / "admitted"
        publication = prepare_publication(
            out,
            baseline,
            layout.path(baseline["q4_relpath"]),
            catalog,
            ok,
            execution,
            [*prov["rejected_candidates"], *rejected],
        )
        path = out / "final_path.json"
        final = json.loads(path.read_bytes())
        final["original_gaps"] = [
            g for g in final["original_gaps"] if g["gap_id"] in allowed
        ]
        policy = binding(root)
        final["backbone_admission"] = policy
        atomic_write_json(path, final)
        rem = out / "remaining_gaps.tsv"
        with rem.open() as f:
            reader = csv.DictReader(f, delimiter="\t")
            header = reader.fieldnames
            remaining = [
                r for r in reader if int(r["end"]) - int(r["start"]) >= MIN_GAP
            ]
        with rem.open("w", newline="") as f:
            w = csv.DictWriter(f, header, delimiter="\t", lineterminator="\n")
            w.writeheader()
            w.writerows(remaining)
        outcomes = [g for g in publication["gap_outcomes"] if g["gap_id"] in allowed]
        publication.update(
            backbone_admission=policy,
            gap_outcomes=outcomes,
            original_gap_count=len(outcomes),
            counts={
                k: sum(g["status"] == k for g in outcomes)
                for k in publication["counts"]
            },
        )
        for name in ("final_path.json", "remaining_gaps.tsv"):
            publication["artifacts"][name] = sha256_file(out / name)
        atomic_write_json(out / "provenance.json", publication)
        original.rename(original.with_name("native-proposal"))
        out.rename(original)
    metadata["provenance_sha256"] = sha256_file(original / "provenance.json")
    atomic_write_json(marker, metadata)
    result["provenance"] = publication
