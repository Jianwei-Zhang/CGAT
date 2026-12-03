#!/usr/bin/env python3

"""CLI-compatible facade for the modular LGZ v2 contract validator."""

import argparse
from functools import wraps
import json
import sys
from pathlib import Path

try:
    from lgz_core.contract import ContractError, DEFAULT_SCHEMA_PATH, validate_contract
except ModuleNotFoundError:  # Imported as server.tools.grt_contract in repository tests.
    from .lgz_core.contract import ContractError, DEFAULT_SCHEMA_PATH, validate_contract

_legacy_validate = validate_contract


@wraps(_legacy_validate)
def validate_contract(bundle_root, schema_path=DEFAULT_SCHEMA_PATH, *, capture=None, publication=False):
    try:
        from workspace_layout import workspace_join
    except ModuleNotFoundError:
        from .workspace_layout import workspace_join
    import csv
    package = workspace_join(Path(bundle_root), "metadata/package.tsv")
    if package.is_file():
        with package.open() as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        if len(rows) == 1 and rows[0].get("schema_version") == "6":
            if rows[0].get("workflow") != "gpm_grt_precomputed_v2" or rows[0].get("recipe_locked") != "true":
                raise ContractError("UNSUPPORTED_SCHEMA", "Invalid user backbone workflow")
            from user_backbone_proof import validate
            try:
                return validate(Path(bundle_root))
            except (ValueError, OSError, KeyError, SystemExit) as exc:
                raise ContractError("INVALID_BACKBONE", str(exc)) from exc
    return _legacy_validate(bundle_root, schema_path, capture=capture, publication=publication)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate a GPM LGZ precomputed package contract")
    parser.add_argument("--bundle", required=True, type=Path, help="Path to the gpm_server bundle root")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA_PATH)
    args = parser.parse_args(argv)
    try:
        summary = validate_contract(args.bundle, args.schema)
    except ContractError as exc:
        print(f"ERROR {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
