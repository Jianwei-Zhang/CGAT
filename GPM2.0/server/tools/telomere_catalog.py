"""A separately owned catalog projection. No mutation of App variant definitions."""

import re

from refinement_tools import TOOLS as GAP
from telomere_config import TOOLS, HOME
from refinement_config import json_file
from run_orchestration import sha256_file
from runtime_verification import verify_sealed_file


def valid_key(key):
    # Historical catalog keys and FASTA names are immutable publication identities.
    return key in {"tel-" + b + "-" + t for b in ("lgz", *GAP) for t in (*TOOLS, "telseeker")}


def current(layout):
    if layout.path(HOME + "/publishing.json").exists():
        raise ValueError("telomere transaction requires recovery before reading results")
    p = layout.path(HOME + "/current.json")
    if not p.exists() and not p.is_symlink():
        return None
    result = json_file(p)
    batch = result["batch"]

    if not re.fullmatch("[0-9a-f]{32}", batch):
        raise ValueError("invalid telomere batch id")
    proof = layout.path(f"{HOME}/batch-publication/{batch}.json")
    if sha256_file(proof) != result["sha256"]:
        raise ValueError("changed telomere batch receipt")
    return json_file(proof)


def catalog_rows(layout):
    state = current(layout) if layout.project_delivery else None
    if not state:
        return []
    rows = []
    for k, v in sorted(state["catalog"].items()):
        if not valid_key(k) or v[0] != k or len(v) != 8:
            raise ValueError("invalid telomere catalog row")
        v = list(v)
        if v[5]:
            pub = state["publications"][k]
            parent = pub["parent"]
            b = parent["parent_id"]
            pointer = layout.path(
                ".runtime/refinement/lgz_baseline.json"
                if b == "lgz"
                else f".runtime/refinement/publication/{b}.json"
            )
            if pointer.exists():
                binding = json_file(pointer)
                tx = (
                    binding.get("binding", {}).get("final_path_sha256")
                    if b == "lgz"
                    else binding.get("transaction")
                )
                if tx != parent["parent_tx"]:
                    v[3] = "historical_parent_changed"
            direct_path = layout.path("05_final/" + v[5])
            if (
                direct_path.is_symlink()
                or v[5] != layout.result_prefix + "." + k + ".fa"
                or not verify_sealed_file(
                    direct_path, v[6], check_header=True, allow_symlink=False, hasher=sha256_file
                )
            ):
                raise ValueError("changed direct telomere FASTA")
        rows.append(v)
    return rows
