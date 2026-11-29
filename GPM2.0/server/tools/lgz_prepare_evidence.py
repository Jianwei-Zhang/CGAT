#!/usr/bin/env python3
"""Prepare validated global, chr-local and supplementary q0 alignment evidence."""
from __future__ import annotations
try:
    from project_minimap import project_policy
except ModuleNotFoundError:
    from .project_minimap import project_policy

import argparse
import os
from pathlib import Path
try:
    from lgz_core import q0_preparation as prep
    from lgz_core.q0_sources import Q0EvidenceError
    from run_resources import execution_threads
    from run_orchestration import OrchestrationContractError
except ModuleNotFoundError:
    from .lgz_core import q0_preparation as prep
    from .lgz_core.q0_sources import Q0EvidenceError
    from .run_resources import execution_threads
    from .run_orchestration import OrchestrationContractError


def published_request(root, mapper, scope):
    """Runner handoff: match upstream inputs, not the regional output inventory.

    The producer publishes MANIFEST atomically. Its consumer still validates
    the admitted evidence; standalone repair retains the full audit/rebuild.
    """
    root = root.resolve()
    ready = prep.workspace_artifact_path(root, prep.MANIFEST)
    if not ready.is_file():
        return None
    try:
        manifest = prep.json_file(ready)
        if manifest.get("schema") != prep.SCHEMA or manifest.get("status") != "success":
            return None
        decision = prep._automatic_scope_decision(root) if scope == prep.AUTO_SCOPE else None
        effective = decision.effective_scope if decision else scope
        policy = prep.supplement_policy(effective)
        builder = prep.builder_identity()
        tool = {**prep.executable_identity(mapper), **project_policy(root)}
        inputs = manifest["inputs"]
        request = prep._request_identity(inputs, tool, policy, builder, decision.record() if decision else None)
        if (not inputs or request != manifest.get("input_fingerprint") or tool != manifest.get("tool")
                or policy != manifest.get("policy") or builder != manifest.get("builder")):
            return None
        # Confirm the published entry points, without opening every child receipt.
        required = {manifest["catalog"]}
        if effective == "positive_threshold":
            required.add(manifest["accepted_selection"])
        for row in manifest["outputs"]:
            if row["path"] in required:
                if prep.artifact_path(root, row["path"]).stat().st_size != row["size"]:
                    return None
                required.remove(row["path"])
                if not required:
                    break
        if required or any(prep.identity(root, row["path"]) != row for row in inputs):
            return None
        return request
    except (OSError, KeyError, TypeError, ValueError, Q0EvidenceError):
        return None  # Missing or stale publication: use ordinary preparation.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--minimap2", default="minimap2")
    parser.add_argument("--supplement-scope", choices=(prep.AUTO_SCOPE, "full", "decision_frontier", prep.PROOF_REPAIR_SCOPE, "positive_threshold"), default="full",
                        help="new workspaces pass auto explicitly; omitted by legacy full-search commands")
    args = parser.parse_args()
    try:
        if os.environ.get("GPM_REPORT_UNIT_ID") == "q0_evidence":
            request = published_request(args.server_dir, args.minimap2, args.supplement_scope)
            if request:
                print(f"LGZ q0 evidence cache hit: {request} (published; no regional output rescan)", flush=True)
                return
        prep.prepare_evidence(args.server_dir, threads=execution_threads(args.threads), minimap2=args.minimap2,
                         supplement_scope=args.supplement_scope)
    except (OSError, ValueError, Q0EvidenceError, OrchestrationContractError) as exc:
        parser.exit(1, f"q0 evidence preparation failed: {exc}\n")


if __name__ == "__main__":
    main()
