"""A portable Server collection, NOT an App automatic patch. No raw reads."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tempfile
import zipfile
from telomere_path import Genome, write_assembly
from run_orchestration import sha256_file


def encode(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=True) + "\n").encode()


def build(path, parent_dir, variants, report, lineage):
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        members = {}
        versions = {}

        def put(f, name=None):
            sha = sha256_file(f)
            name = name or "objects/" + sha
            if name not in members:
                z.write(f, name)
                members[name] = sha
            elif members[name] != sha:
                raise ValueError("duplicate bundle name")
            return sha

        if variants:
            if put(parent_dir / "assembly.fa") != lineage["assembly_sha256"]:
                raise ValueError("bundle parent changed")
            for n in ("provenance.json", "final_path.json", "sources.tsv"):
                put(parent_dir / n, "parent/" + n)
        for key, (final, patch) in variants.items():
            path_data = json.loads((final / "final_path.json").read_text())
            for n in ("provenance.json", "ends.tsv", "final_path.json", "sources.tsv"):
                put(final / n, "variants/" + key + "/" + n)
            versions[key] = {
                "assembly_sha256": sha256_file(final / "assembly.fa"),
                "patch_sha256": put(patch) if path_data["additions"] else None,
            }
        for f in sorted(report.rglob("*")):
            if f.is_file():
                put(f, "report/" + f.relative_to(report).as_posix())
        z.writestr(
            "manifest.json",
            encode(
                dict(
                    schema="cgat.telomere-server-delivery.v1",
                    parent=lineage,
                    variants=versions,
                    members=members,
                )
            ),
        )
    verify(path)


def verify(path):
    with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        m = json.loads(z.read("manifest.json"))
        names = z.namelist()
        if (
            m["schema"] != "cgat.telomere-server-delivery.v1"
            or len(names) != len(set(names))
            or set(names) != set(m["members"]) | {"manifest.json"}
        ):
            raise ValueError("invalid bundle inventory")
        for name, sha in m["members"].items():
            p = PurePosixPath(name)
            if (
                p.is_absolute()
                or ".." in p.parts
                or p.as_posix() != name
                or "\\" in name
                or not re.fullmatch("[a-f0-9]{64}", sha)
            ):
                raise ValueError("unsafe bundle entry")
            h = hashlib.sha256()
            obj = p.parts[0] == "objects"
            if obj and name != "objects/" + sha:
                raise ValueError("invalid object name")
            with z.open(name) as src:
                from contextlib import nullcontext

                with (tmp / sha).open("xb") if obj else nullcontext() as dest:
                    while block := src.read(1 << 20):
                        h.update(block)
                        if obj:
                            dest.write(block)
            if h.hexdigest() != sha:
                raise ValueError("bundle member changed: " + name)
        comparison = json.loads(z.read("report/comparison.json"))
        if comparison["parent"] != m["parent"] or comparison["schema"] != "cgat.telomere-comparison":
            raise ValueError("bundle comparison does not match the parent")
        expected = {
            "tel-" + m["parent"]["parent_id"] + "-" + tool
            for tool, r in comparison["tools"].items()
            if r["status"] == "published"
        }
        if set(m["variants"]) != expected:
            raise ValueError("bundle omits a publication or includes an unverified variant")
        expected_objects = {m["parent"]["assembly_sha256"]} if expected else set()
        expected_objects.update(v["patch_sha256"] for v in m["variants"].values() if v["patch_sha256"])
        if {n for n in names if n.startswith("objects/")} != {"objects/" + h for h in expected_objects}:
            raise ValueError("undeclared sequence object")
        if not expected:
            return m
        if (
            m["members"].get("parent/final_path.json") != m["parent"]["path_sha256"]
            or m["members"].get("parent/provenance.json") != m["parent"]["provenance_sha256"]
        ):
            raise ValueError("unbound parent provenance")
        parent_sha = m["parent"]["assembly_sha256"]
        if "objects/" + parent_sha not in m["members"]:
            raise ValueError("missing parent object")
        with Genome(tmp / parent_sha, tmp) as genome:
            for key, v in m["variants"].items():
                from telomere_catalog import valid_key

                if not valid_key(key):
                    raise ValueError("unknown variant")
                desc = json.loads(z.read(f"variants/{key}/final_path.json"))
                additions = {}
                if desc["parent"] != m["parent"] or desc["key"] != key:
                    raise ValueError("mismatched path lineage")
                if v["patch_sha256"]:
                    if "objects/" + v["patch_sha256"] not in m["members"]:
                        raise ValueError("missing patch object")
                    with Genome(tmp / v["patch_sha256"], tmp) as patches:
                        for k, record in desc["additions"].items():
                            c, s = k.rsplit(".", 1)
                            if c not in genome.records or s not in ("L", "R"):
                                raise ValueError("bad addition end")
                            data = patches.seq(record["id"], 0, record["length"])
                            if (
                                hashlib.sha256(data).hexdigest() != record["sha256"]
                                or len(data) != patches.records[record["id"]][1]
                            ):
                                raise ValueError("addition mismatch")
                            additions[k] = data
                        if {r["id"] for r in desc["additions"].values()} != patches.records.keys():
                            raise ValueError("unreferenced patches")
                elif desc["additions"]:
                    raise ValueError("missing patches")
                output = tmp / "rebuilt.fa"
                write_assembly(genome, additions, output)
                if sha256_file(output) != v["assembly_sha256"]:
                    raise ValueError("delivered FASTA cannot be reconstructed")
                output.unlink()
    return m
