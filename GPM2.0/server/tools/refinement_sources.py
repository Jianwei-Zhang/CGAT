"""Content-bound, indexed source catalog shared by refinement adapters/publication."""
from __future__ import annotations

import csv
from pathlib import Path

try:
    from post_lgz_degap import IndexedFasta, digest, stat_key
    from workspace_layout import workspace_join
    from refinement_path import PathError, identity
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    from .post_lgz_degap import IndexedFasta, digest, stat_key
    from .workspace_layout import workspace_join
    from .refinement_path import PathError, identity
    from .runtime_verification import strict_verify


class FastaCatalog:
    def __init__(self, root: Path, index_directory: Path):
        self.root = root.absolute()
        self.index_directory = index_directory
        self.index_directory.mkdir(parents=True, exist_ok=False)
        self.sources = {}
        self.files = {}

    def register(self, dataset: str, contig: str, path: Path, *, origin: str) -> None:
        key = (dataset, contig)
        path = path.absolute()
        if key in self.sources:
            raise PathError(f"duplicate source registration: {dataset}:{contig}")
        resolved = path.resolve(strict=True)
        if resolved not in self.files:
            before = stat_key(resolved)
            sha256 = digest(resolved)
            index = IndexedFasta(resolved, self.index_directory / (identity(str(resolved)) + ".fa"))
            if stat_key(resolved) != before:
                raise PathError("source changed while being registered")
            self.files[resolved] = {"index": index, "sha256": sha256, "identity": before}
        info = self.files[resolved]
        if contig not in info["index"].records:
            raise PathError(f"missing source sequence: {dataset}:{contig}")
        self.sources[key] = {"path": path, "resolved": resolved, "origin": origin}

    def load_workspace(self) -> None:
        with workspace_join(self.root, "metadata/source_seq_locator.tsv").open(newline="", encoding="utf-8") as stream:
            for row in csv.DictReader(stream, delimiter="\t"):
                self.register(row["dataset_name"], row["seq_name"], workspace_join(self.root, row["fasta_relpath"]), origin="lgz")
        if not self.sources:
            raise PathError("workspace has no source sequences")

    def index(self, dataset, contig):
        try:
            return self.files[self.sources[dataset, contig]["resolved"]]["index"]
        except KeyError as exc:
            raise PathError(f"unregistered source: {dataset}:{contig}") from exc

    def length(self, dataset, contig):
        return self.index(dataset, contig).records[contig][0]

    def fetch(self, dataset, contig, start, end):
        return self.index(dataset, contig).fetch(contig, start, end)

    def verify_unchanged(self):
        for path, info in self.files.items():
            if stat_key(path) != info["identity"]:
                raise PathError(f"registered source changed: {path}")
        for source in self.sources.values():
            if source["path"].resolve(strict=True) != source["resolved"]:
                raise PathError(f"source locator changed: {source['path']}")

    def manifest_rows(self, final_path):
        used = set()
        for chromosome in final_path["chromosomes"]:
            for segment in chromosome["segments"]:
                source = segment.get("source") if segment["kind"] != "gap" else segment.get("refinement_source")
                if source:
                    used.add((source["dataset"], source["contig"]))
        return self.source_rows(used)

    def source_rows(self, used):
        rows = []
        for dataset, contig in sorted(used):
            source = self.sources[dataset, contig]
            try:
                location = source["path"].relative_to(self.root).as_posix()
                scope = "workspace"
            except ValueError:
                location, scope = str(source["path"]), "external"
            rows.append({"dataset": dataset, "contig": contig, "length": self.length(dataset, contig),
                         "fasta_path": location, "path_scope": scope, "origin": source["origin"],
                         "fasta_sha256": self.files[source["resolved"]]["sha256"]})
        return rows

    def baseline_bindings(self):
        used = [key for key, row in self.sources.items() if row["origin"] == "lgz"]
        unique = {}
        for row in self.source_rows(used):
            key = row["path_scope"], row["fasta_path"]
            unique[key] = {name: row[name] for name in ("path_scope", "fasta_path", "fasta_sha256")}
        return [unique[key] for key in sorted(unique)]


def unused_bridge_pool(catalog, baseline, cache):
    """Materialize one immutable, dataset-qualified pool shared by all gap workers."""
    import fcntl
    import hashlib
    import json
    import os
    import tempfile

    used = {(row["dataset"], row["contig"]) for row in catalog.manifest_rows(baseline)}
    members = {}
    # Canonical whole assemblies, not derived chromosome partitions. Old fixtures
    # without a dataset table already register their original FASTAs directly.
    table = workspace_join(catalog.root, "metadata/datasets.tsv")
    originals = {}
    if table.exists():
        with table.open(newline="", encoding="utf-8") as stream:
            originals = {
                r["dataset_name"]: workspace_join(catalog.root, r["fasta_relpath"])
                for r in csv.DictReader(stream, delimiter="\t")
            }
    file_hashes = {}
    input_indexes = {}
    for ds, ctg in sorted(set(catalog.sources) - used):
        record = catalog.sources[ds, ctg]
        if record["origin"] != "lgz":
            continue
        path = originals.get(ds, record["path"])
        if path not in file_hashes:
            file_hashes[path] = digest(path)
        members["src_" + identity([ds, ctg])] = {
            "dataset": ds,
            "contig": ctg,
            "fasta_relpath": path.relative_to(catalog.root).as_posix(),
            "fasta_sha256": file_hashes[path],
        }
    if not members:
        return None
    root = Path(cache) / "bridge-contigs"
    root.mkdir(exist_ok=True, parents=True)
    name = identity(members)
    receipt = root / (name + ".json")
    with (root / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.is_file():
            payload = json.loads(receipt.read_text())
            sha = payload["sha256"]
            pool = root / (sha + ".fa")
            if payload["members"] != members or pool.is_symlink() or not pool.is_file() or pool.stat().st_size <= 0:
                raise PathError("Changed shared bridge pool")
            if strict_verify():
                if digest(pool) != sha:
                    raise PathError("Changed shared bridge pool")
            else:
                with pool.open("rb") as fh:
                    if fh.read(1) != b">":
                        raise PathError("Changed shared bridge pool")
        else:
            h = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
                tmp = Path(stream.name)
                try:
                    for key, m in members.items():
                        ds, ctg = m["dataset"], m["contig"]
                        header = (">" + key + "\n").encode()
                        stream.write(header)
                        h.update(header)
                        path = catalog.root / m["fasta_relpath"]
                        resolved = path.resolve()
                        if resolved not in input_indexes:
                            input_indexes[resolved] = (
                                catalog.files[resolved]["index"]
                                if resolved in catalog.files
                                else IndexedFasta(
                                    path,
                                    catalog.index_directory
                                    / ("bridge-" + identity(str(resolved)) + ".fa"),
                                )
                            )
                        idx = input_indexes[resolved]
                        for block in idx.blocks(ctg, 0, idx.records[ctg][0]):
                            data = block.upper()
                            stream.write(data)
                            h.update(data)
                        stream.write(b"\n")
                        h.update(b"\n")
                    stream.flush()
                    sha = h.hexdigest()
                    pool = root / (sha + ".fa")
                    os.replace(tmp, pool)
                finally:
                    tmp.unlink(missing_ok=True)
            payload = {"members": members, "sha256": sha}
            tmp = receipt.with_suffix(".pending")
            tmp.write_text(json.dumps(payload, sort_keys=True))
            tmp.replace(receipt)
    return {"path": str(pool), **payload}
