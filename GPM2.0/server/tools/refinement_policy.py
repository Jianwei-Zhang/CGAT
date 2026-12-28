"""Shared refinement policy loader, canonical UTF-8 JSON hashing, and election helpers.

Consumes the language-neutral JSON contract in contracts/refinement-policy.json so
Python, Rust, and JS enforce identical tool ordering, alias canonicalization, and
canonical generation hashes.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
from typing import Any

MAX_FLANK_REPLACEMENT_BP = 5000
RAW_TIP_BP = 100

CONTRACT = Path(__file__).resolve().parents[1] / "contracts/refinement-policy.json"
DEFAULT_POLICY_ID = "locus-priority-v2"
LEGACY_POLICY_ID = "locus-priority-v1"
GENERATION_SCHEMA = "cgat.refinement-generation.v2"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class PolicyError(ValueError):
    pass


@lru_cache(maxsize=1)
def load_policy() -> dict[str, Any]:
    raw = json.loads(CONTRACT.read_bytes().decode("utf-8"))
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != "cgat.refinement-policy"
        or raw.get("schema_version") != 1
        or raw.get("default_policy_id") != DEFAULT_POLICY_ID
        or not isinstance(raw.get("policies"), dict)
        or DEFAULT_POLICY_ID not in raw["policies"]
        or LEGACY_POLICY_ID not in raw["policies"]
    ):
        raise PolicyError("invalid or unsupported refinement-policy.json contract")
    return raw


def contract_sha256() -> str:
    return hashlib.sha256(CONTRACT.read_bytes()).hexdigest()


def known_policies() -> tuple[str, ...]:
    return tuple(load_policy()["policies"].keys())


def policy_order(family: str, policy_id: str = DEFAULT_POLICY_ID) -> tuple[str, ...]:
    if family not in ("gap", "tel"):
        raise PolicyError(f"unknown refinement family: {family}")
    policies = load_policy()["policies"]
    if policy_id not in policies:
        raise PolicyError(f"unknown refinement policy_id: {policy_id}")
    order = policies[policy_id].get(family)
    if not isinstance(order, list) or not order or len(set(order)) != len(order):
        raise PolicyError(f"invalid tool order for {policy_id}:{family}")
    return tuple(order)


def family_for_kind(kind: str) -> str:
    if kind == "gap":
        return "gap"
    if kind in ("tel_left", "tel_right", "tel"):
        return "tel"
    raise PolicyError(f"unknown locus kind: {kind}")


def canonical_tool(family: str, name: str, *, allow_alias: bool = True) -> str:
    if family not in ("gap", "tel") or not isinstance(name, str) or not name:
        raise PolicyError(f"invalid tool identifier: {family}:{name!r}")
    aliases = load_policy().get("aliases", {}).get(family, {})
    if name in aliases:
        if not allow_alias:
            raise PolicyError(f"non-canonical tool alias rejected: {name}")
        return aliases[name]
    return name


def validate_tool_list(
    family: str,
    tools: list[str],
    policy_id: str = DEFAULT_POLICY_ID,
    *,
    allow_alias: bool = False,
    require_order: bool = True,
) -> list[str]:
    """Validate a nonempty list of unique tools for a family under a policy.

    Rejects alias+canonical duplicates (e.g. ['degap', 'telseeker']) in one election.
    """
    if not isinstance(tools, list) or not tools:
        raise PolicyError(f"empty or non-list tool selection for {family}")
    order = policy_order(family, policy_id)
    allowed = set(order)
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in tools:
        canon = canonical_tool(family, raw, allow_alias=allow_alias)
        if canon not in allowed:
            raise PolicyError(f"tool {raw!r} is not allowed for {family} under {policy_id}")
        if canon in seen:
            raise PolicyError(f"duplicate or aliased tool {raw!r} in {family} election")
        seen.add(canon)
        normalized.append(canon)
    expected_order = [tool for tool in order if tool in seen]
    if require_order and normalized != expected_order:
        raise PolicyError(f"tools {tools!r} do not follow {policy_id} order for {family}")
    return expected_order if require_order else normalized


def _check_canonical_value(value: Any, *, allow_floats: bool) -> None:
    if value is None or type(value) in (bool, int, str):
        return
    if type(value) is float:
        if not allow_floats:
            raise PolicyError("floating-point values are forbidden in canonical identity descriptors")
        if value != value or value in (float("inf"), float("-inf")):
            raise PolicyError("NaN or infinite float forbidden in canonical JSON")
        return
    if isinstance(value, list):
        for item in value:
            _check_canonical_value(item, allow_floats=allow_floats)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise PolicyError("canonical JSON object keys must be strings")
            _check_canonical_value(item, allow_floats=allow_floats)
        return
    raise PolicyError(f"unsupported value type in canonical JSON: {type(value).__name__}")


def canonical_utf8_json(value: Any, *, allow_floats: bool = False) -> bytes:
    """Serialize to canonical UTF-8 JSON: sorted keys, no whitespace, unescaped UTF-8."""
    _check_canonical_value(value, allow_floats=allow_floats)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: Any, *, allow_floats: bool = False) -> str:
    return hashlib.sha256(canonical_utf8_json(value, allow_floats=allow_floats)).hexdigest()


def generation_id(descriptor: dict[str, Any]) -> str:
    """Compute sha256(canonical_utf8_json(D)) for a v2 automatic generation descriptor."""
    if not isinstance(descriptor, dict) or descriptor.get("schema") != GENERATION_SCHEMA:
        raise PolicyError("descriptor is not cgat.refinement-generation.v2")
    policy_id = descriptor.get("policy_id")
    if policy_id not in load_policy()["policies"]:
        raise PolicyError(f"unsupported generation policy_id: {policy_id!r}")
    return canonical_sha256(descriptor, allow_floats=False)


def select_winner(
    family: str,
    candidates_by_tool: dict[str, dict[str, Any]],
    *,
    enabled_tools: set[str] | list[str] | tuple[str, ...] | None = None,
    policy_id: str = DEFAULT_POLICY_ID,
) -> str | None:
    """Presence first, then fixed tool priority among eligible candidates."""
    order = policy_order(family, policy_id)
    enabled = set(order) if enabled_tools is None else set(enabled_tools)
    # Reject alias + canonical collision in one candidate map.
    canonicalized: dict[str, dict[str, Any]] = {}
    for raw_tool, candidate in candidates_by_tool.items():
        canon = canonical_tool(family, raw_tool, allow_alias=True)
        if canon in canonicalized:
            raise PolicyError(f"conflicting alias/canonical candidate for {family}:{canon}")
        canonicalized[canon] = candidate
    for tool in order:
        if tool not in enabled:
            continue
        cand = canonicalized.get(tool)
        if not cand:
            continue
        if is_candidate_eligible(family, cand):
            return tool
    return None


def is_candidate_eligible(family: str, candidate: dict[str, Any]) -> bool:
    if not isinstance(candidate, dict):
        return False
    if family == "gap":
        return candidate.get("status") == "closed" and bool(candidate.get("eligible", True))
    if family == "tel":
        if "eligible" in candidate:
            return bool(candidate["eligible"])
        return (
            candidate.get("status") == "extended"
            or (
                candidate.get("decision") == "accepted"
                and candidate.get("reason") == "verified_terminal_addition"
                and isinstance(candidate.get("accepted_delta_bp"), int)
                and candidate["accepted_delta_bp"] > 0
            )
        )
    raise PolicyError(f"unknown family: {family}")
