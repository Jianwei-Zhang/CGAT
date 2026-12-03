"""Verified multi-tool Telomere execution and admission for v3 manual batches.

Materializes the frozen snapshot assembly once into an isolated batch stage,
resolves explicit manual motifs strictly against versioned locked rules (no
threshold relaxation), dispatches each selected Tel tool (`degap`, `teloclip`,
`telocomp`) through the locked Tel runtime (`telomere_tools.resolve` +
`telomere_recipes.execute`), and enforces the full `telomere_admission.admit`
motif + read-support + body-integrity gate.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import uuid

from lgz_step3 import load_locked_telomere_rules
from manual_genome import Record
from manual_snapshot import Sources, read_saved
from post_lgz_degap import stat_key
from refinement_native_checkpoint import fasta_facts
from refinement_policy import canonical_sha256
from refinement_tools import ToolError
from run_orchestration import sha256_file
from telomere_admission import admit, molecule_count
from telomere_anchor import (
    portable_evidence_refs,
    portable_rules,
    sanitize_signal,
)
from telomere_path import Genome
from telomere_recipes import execute as execute_tel_recipe
from telomere_tools import load_lock as load_tel_lock, resolve as resolve_tel_runtime
from workspace_migration import durable_json, rename_synced

DNA_IUPAC_NO_N = re.compile(rb"^[ACGTRYSWKMBDHV]+$")
MAX_PATCH_BP = 100_000_000


def _rc_motif(motif: str) -> str:
    return motif.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def resolve_manual_tel_rules(layout, locus: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str] | None:
    """Resolve explicit manual motif strictly against the workspace's locked rules.

    Returns (matched_rules, forward_motif, rule_set_sha256), or None if no locked
    rule matches or the match is ambiguous (no silent threshold relaxation).
    """
    rules_path = layout.path("metadata/grt_telomere_rules.tsv")
    if rules_path.is_symlink() or not rules_path.is_file():
        return None
    try:
        all_rules = load_locked_telomere_rules(layout.root)
    except (OSError, ValueError, KeyError):
        return None
    requested = str(locus["motif"]).upper()
    rc = _rc_motif(requested)
    req_rule_id = locus.get("rule_id")
    matched = [
        r for r in all_rules
        if r["motif"].upper() in (requested, rc)
        and (req_rule_id is None or r["rule_id"] == req_rule_id)
    ]
    if not matched:
        return None
    # Pick canonical forward spelling consistent with telomere_baseline.census.
    ordered = sorted(matched, key=lambda r: (r["rule_id"].endswith("-rc"), r["rule_id"]))
    forward_motif = ordered[0]["motif"].upper()
    clean = portable_rules(matched)
    return matched, forward_motif, canonical_sha256(clean)


def materialize_snapshot_genome(layout, batch_dir: Path, manifest: dict[str, Any]) -> Path:
    """Stream the frozen snapshot assembly once into 01_inputs/snapshot_genome.fa."""
    target = batch_dir / "01_inputs/snapshot_genome.fa"
    receipt = batch_dir / "01_inputs/snapshot_genome.json"
    if target.is_symlink() or receipt.is_symlink():
        raise ValueError("manual snapshot genome destination must not be a symlink")
    if target.exists() and receipt.exists():
        info = read_json_safe(receipt)
        if (
            info.get("snapshot_sha256") == manifest["snapshot_sha256"]
            and sha256_file(target) == info.get("fasta_sha256")
        ):
            return target
        raise ValueError("cached manual snapshot genome changed")

    snapshot = read_saved(batch_dir / "01_inputs/snapshot", manifest)
    with tempfile.TemporaryDirectory(prefix=".snap-fa-", dir=batch_dir / "01_inputs") as tmp:
        temp_dir = Path(tmp)
        staged = temp_dir / "snapshot_genome.fa"
        src = Sources(layout, batch_dir / "01_inputs/snapshot", temp_dir / "idx")
        (temp_dir / "idx").mkdir()
        stats = {}
        with staged.open("xb") as stream:
            for c in snapshot["chromosomes"]:
                out = Record(stream, c["chr"])
                for part in c["segments"]:
                    for block in src.blocks(part):
                        out.add(block)
                stats[c["chr"]] = out.finish()
            src.check()
            stream.flush()
            os.fsync(stream.fileno())
        fasta_sha = sha256_file(staged)
        rename_synced(staged, target)
        durable_json(
            receipt,
            {
                "schema": "cgat.manual-snapshot-genome.v1",
                "snapshot_sha256": manifest["snapshot_sha256"],
                "fasta_sha256": fasta_sha,
                "chromosomes": stats,
            },
        )
    return target


def read_json_safe(path: Path) -> dict[str, Any]:
    import json
    return json.loads(path.read_bytes().decode("utf-8"))


def select_checked_tel_reads(provided: dict[str, Any], override: dict[str, Any]):
    """Validate typed HiFi/ONT reads for manual Telomere tools without trusting paths."""
    from refine_run import ReadsUnavailable, fact

    groups = {
        kind: [row["path"] for row in provided[kind]] if override.get(kind) is None else list(override[kind])
        for kind in ("hifi", "ont")
    }
    if not any(groups.values()):
        raise ReadsUnavailable("Provide HiFi and/or ONT reads on the Server")
    selected = {k: [] for k in ("hifi", "ont")}
    fingerprints = []
    identities = {}
    for kind in ("hifi", "ont"):
        expected = {str(Path(row["path"]).resolve()): row["sha256"] for row in provided[kind]}
        for raw_path in groups[kind]:
            resolved = str(Path(raw_path).resolve())
            path = Path(resolved)
            try:
                if not path.is_file():
                    raise FileNotFoundError(path)
                value_sha, before = fact(path)
            except OSError as exc:
                raise ReadsUnavailable(f"Unreadable {kind} reads; check the Server path") from exc
            if expected.get(resolved) not in (None, value_sha):
                raise ReadsUnavailable(f"The content of the recorded {kind} reads changed; check the inputs")
            selected[kind].append(resolved)
            fingerprints.append({"technology": kind, "path": resolved, "sha256": value_sha})
            identities[path] = before
    return selected, fingerprints, identities


def _endpoint_witness_fact(seeds: Path) -> tuple[int, str]:
    _, facts, _ = fasta_facts(seeds / "endpoint.fa", {"endpoint"})
    info = facts["endpoint"]
    return int(info["length"]), str(info["sha256"])


def _tel_row(
    locus: dict[str, Any],
    tool: str,
    status: str,
    *,
    reason: str | None = None,
    patch: dict[str, Any] | None = None,
    tel_evidence: dict[str, Any] | None = None,
    version: str | None = None,
    revision: str | None = None,
    attempt_id: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "locus_id": locus["id"],
        "family": "tel",
        "tool": tool,
        "status": status,
        "reason": reason,
        "patch": patch,
    }
    if tel_evidence is not None:
        row["tel_evidence"] = tel_evidence
    if version is not None:
        row["version"] = version
    if revision is not None:
        row["revision"] = revision
    if attempt_id is not None:
        row["attempt_id"] = attempt_id
    return row


def execute_manual_tel_loci(
    layout,
    batch_dir: Path,
    batch: str,
    manifest: dict[str, Any],
    tel_loci: list[dict[str, Any]],
    prep_by_id: dict[str, dict[str, Any]],
    override: dict[str, Any],
    threads: int,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, Path], dict[str, list[dict[str, Any]]]]:
    """Run all requested v3 manual Tel (locus, tool) tasks with full verified admission.

    Returns (rows_by_pair, patches_by_relpath, reads_by_tool).
    """
    from refine import verify_prepared
    from refine_run import ReadsUnavailable, check_identities, safe_input_paths

    rows_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    patches: dict[str, Path] = {}
    reads_by_tool: dict[str, list[dict[str, Any]]] = {}

    if not tel_loci:
        return rows_by_pair, patches, reads_by_tool

    # Pre-check per-locus preparation and versioned motif rules.
    runnable_groups: dict[tuple[str, str, str], list[tuple[dict[str, Any], list[dict[str, Any]], Path, dict[str, Any]]]] = defaultdict(list)
    for locus in tel_loci:
        state = prep_by_id[locus["id"]]
        if state["status"] != "prepared":
            for tool in locus["tools"]:
                rows_by_pair[(locus["id"], tool)] = _tel_row(
                    locus, tool, "input_unavailable", reason="locus_preparation_failed"
                )
            continue
        resolved_rules = resolve_manual_tel_rules(layout, locus)
        if resolved_rules is None:
            for tool in locus["tools"]:
                rows_by_pair[(locus["id"], tool)] = _tel_row(
                    locus, tool, "rejected", reason="unresolvable_motif_rule"
                )
            continue
        matched_rules, forward_motif, rule_set_sha = resolved_rules
        seeds = layout.path(state["receipt"]).parent
        prepared = verify_prepared(seeds, batch, locus)
        for tool in locus["tools"]:
            runnable_groups[(tool, forward_motif, rule_set_sha)].append(
                (locus, matched_rules, seeds, prepared)
            )

    if not runnable_groups:
        return rows_by_pair, patches, reads_by_tool

    # Materialize frozen snapshot assembly ONCE for all Tel tools in this batch.
    try:
        snapshot_fa = materialize_snapshot_genome(layout, batch_dir, manifest)
    except (OSError, ValueError, KeyError) as exc:
        for (tool, _, _), items in runnable_groups.items():
            for locus, _, _, _ in items:
                rows_by_pair[(locus["id"], tool)] = _tel_row(
                    locus, tool, "failed", reason="snapshot_materialization_failed"
                )
        return rows_by_pair, patches, reads_by_tool

    tel_lock = load_tel_lock()
    # Validate reads once (shared typed reads across Tel engines).
    try:
        tel_groups, tel_read_fps, tel_read_ids = select_checked_tel_reads(manifest["reads"], override)
        reads_error: str | None = None
    except ReadsUnavailable as exc:
        tel_groups, tel_read_fps, tel_read_ids = None, [], {}
        reads_error = str(exc)

    runtimes: dict[str, tuple[dict[str, Any] | None, str | None]] = {}

    for (tool, forward_motif, rule_set_sha), items in sorted(runnable_groups.items()):
        definition = tel_lock["tools"][tool]
        version = str(definition["version"])
        revision = str(definition["revision"])
        if reads_error is not None:
            for locus, _, _, _ in items:
                rows_by_pair[(locus["id"], tool)] = _tel_row(
                    locus, tool, "missing_reads", reason=reads_error, version=version, revision=revision
                )
            continue
        if tool not in runtimes:
            try:
                runtimes[tool] = (resolve_tel_runtime(tool), None)
            except (OSError, ValueError, KeyError, ToolError) as exc:
                runtimes[tool] = (None, str(exc))
        runtime_info, rt_err = runtimes[tool]
        if rt_err is not None or runtime_info is None:
            for locus, _, _, _ in items:
                rows_by_pair[(locus["id"], tool)] = _tel_row(
                    locus, tool, "failed", reason="runtime_or_input_check_failed", version=version, revision=revision
                )
            continue
        reads_by_tool["tel:" + tool] = tel_read_fps

        attempt_id = uuid.uuid4().hex
        attempt_dir = layout.path(
            (batch_dir / "02_jobs/telomere" / tool / attempt_id).relative_to(layout.root).as_posix()
        )
        attempt_dir.mkdir(parents=True, exist_ok=False)
        started_mono = time.monotonic()
        started_at = datetime.now(timezone.utc).isoformat()
        matched_rules = items[0][1]
        requested_by_end: dict[str, tuple[dict[str, Any], Path, dict[str, Any]]] = {}
        identities = dict(tel_read_ids)
        identities[snapshot_fa] = stat_key(snapshot_fa)

        try:
            for locus, _, seeds, prepared in items:
                side = "L" if locus["kind"] == "tel_left" else "R"
                end_key = f"{locus['chr']}.{side}"
                if end_key in requested_by_end:
                    raise ValueError(f"duplicate manual telomere target end: {end_key}")
                identities.update(safe_input_paths(layout, seeds, prepared))
                requested_by_end[end_key] = (locus, seeds, prepared)
            targets = sorted(requested_by_end.keys())
            census_stub = {"motif": forward_motif, "targets": targets}
            check_identities(identities)

            with tempfile.TemporaryDirectory(dir=attempt_dir, prefix=".tel-work-") as tmp:
                temp = Path(tmp)
                with Genome(snapshot_fa, temp) as parent_genome:
                    proposal, native_status, evidence, recipe = execute_tel_recipe(
                        tool, layout, attempt_dir, parent_genome, census_stub, tel_groups, threads
                    )
                    # Strip any unrequested end before checking? No: fail closed if an engine
                    # claims an unrequested end or let admit() reject it as protected_end!
                    if proposal == parent_genome.path:
                        decisions, accepted = admit(
                            parent_genome, parent_genome, evidence, targets, matched_rules
                        )
                    else:
                        with Genome(proposal, temp) as candidate_genome:
                            decisions, accepted = admit(
                                parent_genome, candidate_genome, evidence, targets, matched_rules
                            )
                    # Assert NO unrequested end was accepted.
                    if set(accepted.keys()) - set(targets):
                        raise ValueError("unrequested chromosome end was accepted in manual telomere run")
                    check_identities(identities)

                    for end_key, (locus, seeds, _) in requested_by_end.items():
                        d = decisions[end_key]
                        chrom = locus["chr"]
                        side = "L" if locus["kind"] == "tel_left" else "R"
                        orig_len, orig_sha = _endpoint_witness_fact(seeds)
                        support = d.get("evidence") or []
                        tel_ev = {
                            "chrom": chrom,
                            "side": side,
                            "rule_set_sha256": rule_set_sha,
                            "native_status": str(native_status),
                            "native_delta_bp": int(d.get("native_delta_bp", 0)),
                            "trim_bp": int(d.get("trim_bp", 0)),
                            "accepted_delta_bp": int(d.get("accepted_delta_bp", 0)),
                            "decision": str(d.get("decision", "unchanged")),
                            "before": sanitize_signal(d.get("before")),
                            "after": sanitize_signal(d.get("after")),
                            "proposal_signal": sanitize_signal(d.get("proposal_signal")),
                            "support_tier": d.get("support_tier"),
                            "distinct_molecules": molecule_count(support) if support else None,
                            "evidence_refs": portable_evidence_refs(support),
                        }
                        if end_key in accepted:
                            seq = accepted[end_key].upper()
                            if len(seq) == 0:
                                status, reason, patch_obj = "no_candidate", "no_positive_terminal_extension", None
                            elif len(seq) > MAX_PATCH_BP:
                                status, reason, patch_obj = "rejected", "native_patch_exceeds_size_limit", None
                            elif not DNA_IUPAC_NO_N.fullmatch(seq):
                                status, reason, patch_obj = "rejected", "terminal_extension_contains_ns", None
                            else:
                                seq_sha = hashlib.sha256(seq).hexdigest()
                                patch_rel = f"patches/{seq_sha}.seq"
                                patch_file = attempt_dir / f"{locus['id']}.{tool}.seq"
                                patch_file.write_bytes(seq)
                                patches[patch_rel] = patch_file
                                status, reason = "extended", None
                                patch_obj = {
                                    "operation": "prepend_tel" if side == "L" else "append_tel",
                                    "original_length": orig_len,
                                    "original_sha256": orig_sha,
                                    "path": patch_rel,
                                    "length": len(seq),
                                    "sha256": seq_sha,
                                }
                        else:
                            dec = d.get("decision", "unchanged")
                            status = "rejected" if dec == "rejected" else "no_candidate"
                            reason = str(d.get("reason") or "no_candidate")
                            patch_obj = None
                        rows_by_pair[(locus["id"], tool)] = _tel_row(
                            locus,
                            tool,
                            status,
                            reason=reason,
                            patch=patch_obj,
                            tel_evidence=tel_ev,
                            version=version,
                            revision=revision,
                            attempt_id=attempt_id,
                        )
            elapsed = round(max(0.0, time.monotonic() - started_mono), 3)
            durable_json(
                attempt_dir / "completion.json",
                {
                    "schema": "cgat.manual-telomere-completion.v1",
                    "batch_sha256": batch,
                    "tool": tool,
                    "attempt_id": attempt_id,
                    "rule_set_sha256": rule_set_sha,
                    "targets": targets,
                    "timing": {
                        "elapsed_seconds": elapsed,
                        "started_at": started_at,
                        "ended_at": datetime.now(timezone.utc).isoformat(),
                    },
                },
            )
        except (OSError, ValueError, KeyError, TypeError, ToolError) as exc:
            elapsed = round(max(0.0, time.monotonic() - started_mono), 3)
            durable_json(
                attempt_dir / "failure.json",
                {
                    "type": type(exc).__name__,
                    "reason": str(exc),
                    "tool": tool,
                    "timing": {
                        "elapsed_seconds": elapsed,
                        "started_at": started_at,
                        "ended_at": datetime.now(timezone.utc).isoformat(),
                    },
                },
            )
            for locus, _, _, _ in items:
                rows_by_pair[(locus["id"], tool)] = _tel_row(
                    locus,
                    tool,
                    "failed",
                    reason="native_execution_or_evidence_failed",
                    version=version,
                    revision=revision,
                    attempt_id=attempt_id,
                )

    return rows_by_pair, patches, reads_by_tool
