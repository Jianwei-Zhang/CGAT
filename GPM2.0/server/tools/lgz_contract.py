#!/usr/bin/env python3

"""CLI-compatible facade for the modular LGZ v2 contract validator."""

import argparse
from functools import wraps
import json

try:
    from runtime_verification import strict_audit, strict_verify, trust_upstream
except ModuleNotFoundError:
    from .runtime_verification import strict_audit, strict_verify, trust_upstream
import sys
from pathlib import Path

try:
    from lgz_core.contract import ContractError, DEFAULT_SCHEMA_PATH, validate_contract
except ModuleNotFoundError:  # Imported as server.tools.grt_contract in repository tests.
    from .lgz_core.contract import ContractError, DEFAULT_SCHEMA_PATH, validate_contract

try:
    from lgz_core.contract.fast import validate_contract_fast
except ModuleNotFoundError:
    from .lgz_core.contract.fast import validate_contract_fast

_legacy_validate = validate_contract


@wraps(_legacy_validate)
def validate_contract(bundle_root, schema_path=DEFAULT_SCHEMA_PATH, *, capture=None, publication=False, runtime=None):
    fast = not strict_verify() and (trust_upstream() if runtime is None else runtime)
    try:
        from workspace_layout import workspace_join
    except ModuleNotFoundError:
        from .workspace_layout import workspace_join
    import csv
    package = workspace_join(Path(bundle_root), "metadata/package.tsv")
    if package.is_file():
        with package.open() as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        if (len(rows) == 1 and rows[0].get("schema_version") == "6"
                and not fast):
            if rows[0].get("workflow") != "gpm_grt_precomputed_v2" or rows[0].get("recipe_locked") != "true":
                raise ContractError("UNSUPPORTED_SCHEMA", "Invalid user backbone workflow")
            from user_backbone_proof import validate
            try:
                return validate(Path(bundle_root))
            except (ValueError, OSError, KeyError, SystemExit) as exc:
                raise ContractError("INVALID_BACKBONE", str(exc)) from exc
    if fast:
        if capture is None:
            return validate_contract_fast(bundle_root, schema_path, publication=publication)
        try:
            from lgz_core.contract.validation_pass import ValidationPass, signature
        except ModuleNotFoundError:
            from .lgz_core.contract.validation_pass import ValidationPass, signature
        root = Path(bundle_root).resolve()
        check = ValidationPass(root)
        with check.checking():
            summary = validate_contract_fast(root, schema_path, publication=publication)
        capture.update(fast=True, schema=signature(Path(schema_path)), files={str(p.relative_to(root)): v for p,v in check.inputs.items()})
        return summary
    return _legacy_validate(bundle_root, schema_path, capture=capture, publication=publication)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate a GPM LGZ precomputed package contract")
    parser.add_argument("--bundle", required=True, type=Path, help="Path to the gpm_server bundle root")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--strict-verify", action="store_true", help="full audit (always enabled for this CLI)")
    args = parser.parse_args(argv)
    try:
        with strict_audit():
            summary = validate_contract(args.bundle, args.schema, runtime=False)
    except ContractError as exc:
        print(f"ERROR {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
