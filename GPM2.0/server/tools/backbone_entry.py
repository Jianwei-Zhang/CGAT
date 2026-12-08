"""Schema 6: immutable intake, independent working and comparison axes."""

import argparse
import json
import shutil
import tempfile
from pathlib import Path

from backbone_gap_policy import POLICY
from backbone_input import scan
from run_orchestration import atomic_write_json, fingerprint, sha256_file
from runtime_verification import file_stat_stamp, verify_sealed_file
from workspace_layout import workspace_join

PRIMARY = "cgat_backbone"
AXIS = "Initial_user_backbone"
ENTRY = "metadata/backbone_entry.json"
PRIVATE = ".runtime/backbone"


def entry(root):
    return json.loads(workspace_join(root, ENTRY).read_bytes())


def fresh(options):
    if "--backbone" not in options:
        if "--ref" not in options or "--ds" not in options:
            raise ValueError(
                "A new workspace requires --ref and --ds; see run.sh --help"
            )
        return
    direct = not options.get("--ds")
    if direct and not (options.get("--hifi") or options.get("--ont")):
        raise ValueError("--backbone without --ds requires --hifi and/or --ont")
    if direct and "--max-fill" in options:
        raise ValueError("--max-fill requires donor LGZ")
    path = Path(options["--backbone"][0][0])
    for ds in options.get("--ds", []):
        if Path(ds[-1]).samefile(path) or ds[0].casefold() == PRIMARY:
            raise ValueError("Backbone cannot also be an explicit donor")
    scan(path)


def materialize(root, source, reference, label, donors):
    home = workspace_join(root, PRIVATE)
    if (home / "input.json").exists():
        verify(root)
        cfg = entry(root)
        seal = json.loads((home / "input.json").read_bytes())
        originals = [h for n, h in seal["files"].items() if n.startswith("original.")]
        if (
            originals != [sha256_file(source)]
            or cfg["donor_datasets"] != donors
            or (sha256_file(reference) if reference else None)
            != seal.get("external_input_sha256")
            or (reference and label != cfg["comparison"]["label"])
        ):
            raise ValueError(
                "Backbone inputs differ from frozen intake; use a new workspace"
            )
        return
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home) as temp:
        tmp = Path(temp)
        raw = tmp / (
            "original.fa.gz" if source.suffix.lower() == ".gz" else "original.fa"
        )
        shutil.copyfile(source, raw)
        with (tmp / "targets.fa").open("wb") as stream:
            records = scan(raw, stream)
        comparison = {
            "role": "initial_backbone",
            "label": "Initial user backbone",
            "records_sha256": fingerprint(records),
        }
        if reference:
            with (tmp / "external.fa").open("wb") as stream:
                other = scan(reference, stream, comparison=True)
            comparison = {
                "role": "external",
                "label": label,
                "records_sha256": fingerprint(other),
            }
        public = dict(
            schema="cgat.backbone-entry.v1",
            backbone_mode="user_supplied",
            entry_mode="B" if donors else "C",
            reference_mode="external" if reference else "self_backbone",
            working_axis={
                "role": "initial_backbone",
                "dataset": PRIMARY,
                "records_sha256": fingerprint(records),
            },
            comparison=comparison,
            target_order=[r["id"] for r in records],
            gap_policy=POLICY,
            repair_execution="donor_lgz" if donors else "direct",
            donor_datasets=donors,
            records=records,
        )
        launch = workspace_join(root, ".run_all/launch.json")
        if launch.is_file():
            receipt = json.loads(launch.read_bytes()).get("science_sha256", {})
            if receipt.get(str(source.resolve())) != sha256_file(raw) or (
                reference
                and receipt.get(str(reference.resolve())) != sha256_file(reference)
            ):
                raise ValueError("Backbone/comparison input changed during preparation")
        for f in list(tmp.iterdir()):
            f.replace(home / f.name)
        atomic_write_json(workspace_join(root, ENTRY), public)
        hashes = {p.name: sha256_file(p) for p in home.iterdir() if p.is_file()}
        file_stats = {p.name: file_stat_stamp(p) for p in home.iterdir() if p.is_file()}
        atomic_write_json(
            home / "input.json",
            dict(
                external_input_sha256=sha256_file(reference) if reference else None,
                files=hashes,
                file_stats=file_stats,
                entry_sha256=sha256_file(workspace_join(root, ENTRY)),
            ),
        )


def seal_datasets(root):
    """Bind materialized donor bytes before alignment, while the preparation lock is held."""
    from lgz_core.common import read_tsv

    cfg = entry(root)
    rows = read_tsv(workspace_join(root, "metadata/datasets.tsv"))
    if [r["dataset_name"] for r in rows] != [PRIMARY, *cfg["donor_datasets"]]:
        raise ValueError("Backbone source inventory differs from intake")
    axis = read_tsv(workspace_join(root, "metadata/reference.tsv"))[0]
    digest = sha256_file(workspace_join(root, PRIVATE) / "targets.fa")
    if any(
        sha256_file(workspace_join(root, r["fasta_relpath"])) != digest
        for r in [axis, rows[0]]
    ):
        raise ValueError(
            "Backbone working axis and declared source must match the canonical intake"
        )
    hashes = {
        r[k]: sha256_file(workspace_join(root, r[k]))
        for r in [axis, *rows]
        for k in ("fasta_relpath", "fai_relpath")
    }
    dest = workspace_join(root, PRIVATE) / "assemblies.json"
    if dest.exists() and json.loads(dest.read_bytes()) != hashes:
        raise ValueError("Materialized backbone sources changed during preparation")
    atomic_write_json(dest, hashes)


def origin(root):
    cfg = entry(root)
    return {
        "backbone_mode": cfg["backbone_mode"],
        "reference_mode": cfg["reference_mode"],
        "backbone_entry": {
            "relpath": ENTRY,
            "sha256": sha256_file(workspace_join(root, ENTRY)),
        },
    }


def verify(root):
    from runtime_verification import trust_upstream
    if trust_upstream():
        return
    home = workspace_join(root, PRIVATE)
    saved = json.loads((home / "input.json").read_bytes())
    stats = saved.get("file_stats") or {}
    if sha256_file(workspace_join(root, ENTRY)) != saved["entry_sha256"] or any(
        Path(name).name != name
        or not verify_sealed_file(
            home / name, digest, stamp=stats.get(name), check_header=True, hasher=sha256_file
        )
        for name, digest in saved["files"].items()
    ):
        raise ValueError("Frozen backbone intake changed; use a new -o workspace")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("source", type=Path)
    p.add_argument("--seal-datasets", action="store_true")
    p.add_argument("--root", type=Path)
    p.add_argument("--external", type=Path)
    p.add_argument("--label", default="external")
    p.add_argument("--donor", action="append", default=[])
    a = p.parse_args()
    if a.seal_datasets:
        seal_datasets(a.root)
    elif a.root:
        materialize(a.root, a.source, a.external, a.label, a.donor)
    else:
        scan(a.source)
