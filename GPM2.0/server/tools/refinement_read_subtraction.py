"""Shared CGAT whole-genome ReadSubtraction cache and Step3 -> Step4 safe reuse.

Calls the vendored DEGAP2.0 ``ReadSubtraction.py`` once per
``(conversion_key, baseline_sha256, policy, motif, options)`` under the shared
conversion lock, publishes read-only ``0o444`` outputs atomically, and allows
Step4 ``TelSeeker`` to reuse Step3's verified classification whenever Step4's
baseline differs from Step3's baseline strictly by accepted gap-interior edits
with unchanged chromosome ends and matching telomere motif.
"""
from __future__ import annotations

from collections import Counter
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

try:
    from refinement_recipes import _conversion_flight
    from refinement_tools import ToolError, fingerprint
    from run_orchestration import sha256_file
    from workspace_layout import WorkspaceLayout
except ModuleNotFoundError:
    from .refinement_recipes import _conversion_flight
    from .refinement_tools import ToolError, fingerprint
    from .run_orchestration import sha256_file
    from .workspace_layout import WorkspaceLayout

CACHE_SCHEMA = "cgat.read-subtraction-cache.v1"
DEGAP_CORE_BIN = Path(__file__).resolve().parent / "degap_core" / "bin"


def _load_degap_modules():
    """Import vendored ReadStore and ReadSubtraction from degap_core/bin."""
    bin_dir = str(DEGAP_CORE_BIN)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    read_store = importlib.import_module("ReadStore")
    read_sub = importlib.import_module("ReadSubtraction")
    return read_store, read_sub


def _normalize_motif(motif: str | None) -> str | None:
    if motif is None:
        return None
    cleaned = str(motif).strip().upper()
    if not cleaned:
        return None
    if not re.fullmatch(r"[ACGT]+", cleaned):
        raise ToolError(f"invalid read-subtraction telomere motif: {motif!r}")
    return cleaned


def resolve_workspace_telomere_motif(root: Path) -> str | None:
    """Resolve the unique canonical telomere motif from workspace Q3 census, if available."""
    try:
        layout = WorkspaceLayout.detect(Path(root).resolve())
        rules_path = layout.path("metadata/grt_telomere_rules.tsv")
        status_path = layout.path("grt/evidence/step3/terminal_status.tsv")
        if not rules_path.is_file() or not status_path.is_file():
            return None
        try:
            from lgz_step3 import load_locked_telomere_rules, read_tsv
            from post_lgz_telseeker import plan
        except ModuleNotFoundError:
            from .lgz_step3 import load_locked_telomere_rules, read_tsv
            from .post_lgz_telseeker import plan
        rules = load_locked_telomere_rules(layout.root)
        rows = read_tsv(status_path)
        ends, _, _, _ = plan(rows, rules)
        statuses = {(r["chr"], r["terminal"]): r["final_status"] for r in rows}
        motifs = {r["rule_id"]: r["motif"].upper() for r in rules}
        families: dict[str, str] = {}
        for rid, motif in sorted(motifs.items(), key=lambda row: row[0].endswith("-rc")):
            rc = motif.translate(str.maketrans("ACGT", "TGCA"))[::-1]
            families.setdefault(motif, families.get(rc, motif))
            families.setdefault(rc, families[motif])
        counts: Counter[str] = Counter()
        for row in rows:
            if statuses.get((row["chr"], row["terminal"])) == "unresolved":
                continue
            ids = json.loads(row["matched_rule_ids_json"])
            counts.update({families[motifs[i]] for i in ids if i in motifs})
        if not counts:
            return None
        peak = max(counts.values())
        top = [m for m, n in counts.items() if n == peak]
        return top[0] if len(top) == 1 else None
    except Exception:
        return None


def _read_regular_json(path: Path) -> dict | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _minimap2_identity() -> dict:
    mapper = shutil.which("minimap2")
    if not mapper:
        raise ToolError("minimap2 executable not found on PATH for read subtraction")
    resolved = Path(mapper).resolve(strict=True)
    try:
        version = subprocess.check_output([str(resolved), "--version"], text=True).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError(f"failed to probe minimap2 version: {exc}") from exc
    return {"version": version, "sha256": sha256_file(resolved)}


def _fasta_chromosome_lengths(fasta_path: Path) -> dict[str, int]:
    """Return exact {chrom: length} using validated .fai when available, else streaming scan."""
    path = Path(fasta_path).resolve(strict=True)
    fai = Path(str(path) + ".fai")
    if fai.is_file() and not fai.is_symlink() and fai.stat().st_size > 0:
        try:
            read_store, _ = _load_degap_modules()
            with read_store.FaiReadStore(path, fai_path=fai, directory=path.parent) as store:
                return {key: row[3] for key, row in store._rows.items()}
        except Exception:
            pass
    _, read_sub = _load_degap_modules()
    lengths, _ = read_sub.targets(path)
    return lengths


def verify_step3_to_step4_ancestry(
    step4_baseline: Path,
    step3_baseline_sha256: str,
    *,
    step3_baseline: Path | None = None,
    step3_depth_summary: dict | None = None,
) -> tuple[bool, str]:
    """Verify Step4 baseline is identical to Step3 baseline or differs ONLY by gap-interior edits.

    Returns ``(True, reason)`` iff Step3's read-subtraction classification is provably safe
    to reuse for Step4 without re-running whole-genome alignment; otherwise ``(False, reason)``.
    """
    baseline = Path(step4_baseline).resolve(strict=True)
    if baseline.is_symlink() or not baseline.is_file():
        return False, "invalid_step4_baseline"
    step4_sha = sha256_file(baseline)
    if step4_sha == step3_baseline_sha256:
        return True, "identical_baseline"

    parent_dir = baseline.parent
    final_path_file = parent_dir / "final_path.json"
    provenance_file = parent_dir / "provenance.json"
    final_path = _read_regular_json(final_path_file)
    provenance = _read_regular_json(provenance_file)
    if final_path is None or provenance is None:
        return False, "missing_step3_publication_receipts"

    if (
        provenance.get("schema") != "cgat.refinement-publication"
        or provenance.get("schema_version") != 1
        or final_path.get("schema") != "cgat.refined-final-path"
        or final_path.get("schema_version") != 1
    ):
        return False, "unsupported_publication_schema"

    artifacts = provenance.get("artifacts")
    if not isinstance(artifacts, dict):
        return False, "missing_publication_artifacts"
    if (
        artifacts.get("assembly.fa") != step4_sha
        or artifacts.get("final_path.json") != sha256_file(final_path_file)
    ):
        return False, "publication_artifact_digest_mismatch"

    ancestry = final_path.get("baseline")
    if (
        not isinstance(ancestry, dict)
        or ancestry != provenance.get("baseline")
        or ancestry.get("assembly_sha256") != step3_baseline_sha256
    ):
        return False, "baseline_ancestry_mismatch"

    original_gaps = final_path.get("original_gaps")
    edits = final_path.get("edits")
    chromosomes = final_path.get("chromosomes")
    if (
        not isinstance(original_gaps, list)
        or not isinstance(edits, list)
        or not isinstance(chromosomes, list)
        or not chromosomes
    ):
        return False, "malformed_final_path_structure"

    gap_by_id: dict[str, dict] = {}
    for gap in original_gaps:
        if not isinstance(gap, dict) or not isinstance(gap.get("gap_id"), str):
            return False, "malformed_original_gap"
        gap_by_id[gap["gap_id"]] = gap

    edits_by_id: dict[str, dict] = {}
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("edit_id"), str):
            return False, "malformed_edit"
        edits_by_id[edit["edit_id"]] = edit

    seen_edits: set[str] = set()
    expected_b4_lengths: dict[str, int] = {}
    expected_b3_lengths: dict[str, int] = {}
    for chrom in chromosomes:
        if not isinstance(chrom, dict):
            return False, "malformed_chromosome"
        cname = chrom.get("chr")
        out_len = chrom.get("length")
        lifts = chrom.get("coordinate_lift")
        if (
            not isinstance(cname, str)
            or not cname
            or cname in expected_b4_lengths
            or type(out_len) is not int
            or out_len <= 0
            or not isinstance(lifts, list)
            or not lifts
        ):
            return False, "malformed_coordinate_lift"

        b_cur = 0
        o_cur = 0
        for lift in lifts:
            if not isinstance(lift, dict):
                return False, "malformed_lift_entry"
            kind = lift.get("kind")
            bs, be = lift.get("baseline_start"), lift.get("baseline_end")
            os_, oe = lift.get("output_start"), lift.get("output_end")
            if (
                kind not in ("retained", "replacement")
                or any(type(v) is not int for v in (bs, be, os_, oe))
                or bs != b_cur
                or os_ != o_cur
                or be < bs
                or oe < os_
            ):
                return False, "discontinuous_coordinate_lift"
            if kind == "retained" and (be - bs) != (oe - os_):
                return False, "retained_lift_length_mismatch"
            b_cur = be
            o_cur = oe
        if o_cur != out_len or b_cur <= 0:
            return False, "chromosome_length_lift_mismatch"

        expected_b4_lengths[cname] = out_len
        expected_b3_lengths[cname] = b_cur

        # Both chromosome ends MUST be strictly retained (untouched by Step3 edits).
        first, last = lifts[0], lifts[-1]
        if (
            first["kind"] != "retained"
            or first["baseline_start"] != 0
            or first["output_start"] != 0
            or first["baseline_end"] <= 0
        ):
            return False, "left_chromosome_end_modified"
        if (
            last["kind"] != "retained"
            or last["output_end"] != out_len
            or last["baseline_end"] != b_cur
            or last["baseline_end"] <= last["baseline_start"]
        ):
            return False, "right_chromosome_end_modified"

        for lift in lifts:
            if lift["kind"] != "replacement":
                continue
            eid = lift.get("edit_id")
            if not isinstance(eid, str) or eid not in edits_by_id or eid in seen_edits:
                return False, "unknown_or_duplicate_replacement_edit"
            seen_edits.add(eid)
            edit = edits_by_id[eid]
            if (
                edit.get("chromosome") != cname
                or edit.get("start") != lift["baseline_start"]
                or edit.get("end") != lift["baseline_end"]
            ):
                return False, "replacement_lift_edit_mismatch"
            if edit["start"] <= 0 or edit["end"] >= b_cur:
                return False, "edit_touches_chromosome_end"
            gids = edit.get("gap_ids")
            if not isinstance(gids, list) or not gids:
                return False, "edit_missing_gap_ids"
            for gid in gids:
                gap = gap_by_id.get(gid)
                if (
                    gap is None
                    or gap.get("chromosome") != cname
                    or type(gap.get("start")) is not int
                    or type(gap.get("end")) is not int
                    or gap["start"] <= 0
                    or gap["end"] >= b_cur
                    or gap["start"] >= gap["end"]
                ):
                    return False, "edit_gap_not_strictly_interior"

    if seen_edits != set(edits_by_id):
        return False, "unaccounted_step3_edits"

    # Cross-check actual Step4 FASTA chromosome names & lengths against final_path.json.
    try:
        actual_b4_lengths = _fasta_chromosome_lengths(baseline)
    except Exception:
        return False, "step4_fasta_unreadable"
    if actual_b4_lengths != expected_b4_lengths:
        return False, "step4_chromosome_inventory_mismatch"

    # Cross-check B3 chromosome names & exact lengths against B3 FASTA / receipt depth summary.
    if step3_baseline is not None:
        b3_path = Path(step3_baseline)
        if b3_path.is_symlink() or not b3_path.is_file():
            return False, "step3_baseline_missing"
        try:
            actual_b3_lengths = _fasta_chromosome_lengths(b3_path)
        except Exception:
            return False, "step3_baseline_unreadable"
        if actual_b3_lengths != expected_b3_lengths:
            return False, "step3_chromosome_inventory_mismatch"
    if isinstance(step3_depth_summary, dict) and step3_depth_summary:
        if set(step3_depth_summary) != set(expected_b3_lengths):
            return False, "step3_depth_summary_chromosome_mismatch"

    return True, "gap_interior_only_edits"


def _set_readonly_tree(directory: Path) -> None:
    for product in directory.iterdir():
        if product.is_file() and not product.is_symlink():
            product.chmod(product.stat().st_mode & ~0o222)


def _verify_dir_no_symlinks(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ToolError(f"invalid read-subtraction cache directory: {directory}")
    for member in directory.iterdir():
        if member.is_symlink():
            raise ToolError(f"refusing symlink in read-subtraction cache: {member}")


def _entry_from_receipt(
    *,
    sub_dir: Path,
    sub_key: str,
    receipt: dict,
    receipt_path: Path,
    cache_hit: bool,
    reused_from_step3: bool,
    reuse_reason: str | None = None,
) -> dict:
    return {
        "schema": CACHE_SCHEMA,
        "mode": receipt["mode"],
        "platform": receipt["platform"],
        "cache_hit": cache_hit,
        "reused_from_step3": reused_from_step3,
        "reuse_reason": reuse_reason,
        "sub_key": sub_key,
        "directory": str(sub_dir),
        "receipt_path": str(receipt_path),
        "receipt_sha256": sha256_file(receipt_path),
        "output_fasta": receipt["output_fasta"]["path"],
        "output_fai": receipt["output_fai"]["path"] if receipt.get("output_fai") else None,
        "parent_fasta": receipt["parent_fasta"]["path"],
        "baseline_fasta": receipt["baseline_fasta"]["path"],
        "baseline_sha256": receipt["baseline_fasta"]["sha256"],
        "subtracted_ids": receipt["subtracted_ids"]["path"],
        "motif": receipt.get("options", {}).get("motif"),
        "counts": receipt.get("counts", {}),
        "fail_closed_reason": receipt.get("fail_closed_reason"),
    }


def verify_subtraction_entry(entry: dict, *, platform: str, parent_fasta: Path) -> dict:
    """Fail-closed cryptographic verification of a cached ReadSubtraction entry."""
    _, read_sub = _load_degap_modules()
    receipt_path = Path(entry["receipt_path"])
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise ToolError(f"missing read-subtraction receipt: {receipt_path}")
    actual_sha = sha256_file(receipt_path)
    if actual_sha != entry.get("receipt_sha256"):
        raise ToolError(f"tampered read-subtraction receipt: {receipt_path}")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        read_sub.verify(
            receipt,
            platform=platform,
            output=entry["output_fasta"],
            baseline=entry["baseline_fasta"],
            parent=parent_fasta,
        )
    except Exception as exc:
        raise ToolError(f"read-subtraction receipt verification failed: {exc}") from exc
    return receipt


def prepare_read_subtraction(
    conversion: dict,
    baseline: Path,
    platform: str,
    *,
    mode: str = "off",
    threads: int = 1,
    policy: dict | None = None,
    motif: str | None = None,
    edge: int = 500,
    min_gap_dist: int | None = None,
    tel_n: int = 100,
    tel_r: float = 0.6,
    tel_mm: int = 0,
    allow_step3_reuse: bool = False,
) -> dict | None:
    """Run or reuse cached whole-genome ReadSubtraction for one converted read library."""
    if mode == "off":
        return None
    if mode not in ("shadow", "auto"):
        raise ToolError(f"unsupported read_subtraction mode: {mode!r}")
    if platform not in ("hifi", "ont"):
        raise ToolError(f"unsupported read_subtraction platform: {platform!r}")
    if type(threads) is not int or threads < 1:
        raise ToolError("read_subtraction threads must be a positive integer")

    read_store, read_sub = _load_degap_modules()
    parent_fasta = Path(conversion["fasta"]).resolve(strict=True)
    parent_dir = parent_fasta.parent
    conversion_json = parent_dir / "conversion.json"
    if conversion_json.is_symlink() or not conversion_json.is_file():
        raise ToolError(f"missing conversion receipt for read subtraction: {conversion_json}")

    baseline_resolved = Path(baseline).resolve(strict=True)
    if baseline_resolved.is_symlink() or not baseline_resolved.is_file():
        raise ToolError(f"invalid baseline FASTA for read subtraction: {baseline}")

    motif_norm = _normalize_motif(motif)
    parent_stats = read_store.fasta_stats(parent_fasta, directory=parent_dir)
    seed_len = int(parent_stats["SeedLength"])
    opts = {
        "seed_len": seed_len,
        "edge": int(edge),
        "motif": motif_norm,
        "min_gap_dist": min_gap_dist,
        "tel_n": int(tel_n),
        "tel_r": float(tel_r),
        "tel_mm": int(tel_mm),
    }

    conversion_key = parent_dir.name
    conversion_sha = sha256_file(conversion_json)
    baseline_sha = sha256_file(baseline_resolved)
    normalized_policy = dict(policy) if isinstance(policy, dict) else {}
    engine_sha = sha256_file(DEGAP_CORE_BIN / "ReadSubtraction.py")
    mapper_identity = _minimap2_identity()

    key_binding = {
        "schema": CACHE_SCHEMA,
        "conversion_key": conversion_key,
        "conversion_sha256": conversion_sha,
        "platform": platform,
        "mode": mode,
        "baseline_path": str(baseline_resolved),
        "baseline_sha256": baseline_sha,
        "policy": normalized_policy,
        "options": opts,
        "engine_sha256": engine_sha,
        "minimap2": mapper_identity,
    }
    sub_key = fingerprint(key_binding)
    sub_root = parent_dir / "subtracted"
    sub_dir = sub_root / sub_key

    if sub_root.is_symlink():
        raise ToolError(f"refusing symlinked read-subtraction cache root: {sub_root}")

    with _conversion_flight(sub_root, [str(parent_fasta), platform, mode]):
        # 1. Exact cache hit (fail-closed on any corruption or tampering).
        if sub_dir.exists() or sub_dir.is_symlink():
            _verify_dir_no_symlinks(sub_dir)
            receipt_path = sub_dir / "read-subtraction.json"
            binding_path = sub_dir / "cache-binding.json"
            if receipt_path.is_symlink() or not receipt_path.is_file():
                raise ToolError(f"incomplete read-subtraction cache entry: {sub_dir}")
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                if receipt.get("mode") != mode or receipt.get("options") != opts:
                    raise ValueError("cached read-subtraction receipt options mismatch")
                read_sub.verify(receipt, platform=platform, parent=parent_fasta, baseline=baseline_resolved)
            except Exception as exc:
                raise ToolError(f"existing read-subtraction cache is corrupted or tampered: {exc}") from exc
            if binding_path.exists() or binding_path.is_symlink():
                saved_binding = _read_regular_json(binding_path)
                if (
                    saved_binding is None
                    or saved_binding.get("binding") != key_binding
                    or saved_binding.get("receipt_sha256") != sha256_file(receipt_path)
                ):
                    raise ToolError(f"tampered read-subtraction cache binding: {binding_path}")
            return _entry_from_receipt(
                sub_dir=sub_dir,
                sub_key=sub_key,
                receipt=receipt,
                receipt_path=receipt_path,
                cache_hit=True,
                reused_from_step3=False,
            )

        # 2. Step3 -> Step4 safe reuse: scan sibling entries for the same conversion,
        #    platform, mode, policy, mapper, and motif whose baseline is a verified ancestor.
        if allow_step3_reuse and sub_root.is_dir():
            for cand in sorted(sub_root.iterdir()):
                if cand.name.startswith(".") or cand == sub_dir or cand.is_symlink() or not cand.is_dir():
                    continue
                binding_path = cand / "cache-binding.json"
                receipt_path = cand / "read-subtraction.json"
                saved_binding = _read_regular_json(binding_path)
                cand_receipt_raw = _read_regular_json(receipt_path)
                if saved_binding is not None:
                    b = saved_binding.get("binding") or {}
                    if (
                        b.get("schema") != CACHE_SCHEMA
                        or b.get("conversion_key") != conversion_key
                        or b.get("conversion_sha256") != conversion_sha
                        or b.get("platform") != platform
                        or b.get("mode") != mode
                        or b.get("policy") != normalized_policy
                        or b.get("options") != opts
                        or b.get("engine_sha256") != engine_sha
                        or b.get("minimap2") != mapper_identity
                    ):
                        continue
                    cand_baseline_sha = b.get("baseline_sha256")
                    cand_baseline_raw = b.get("baseline_path")
                else:
                    if (
                        cand_receipt_raw is None
                        or cand_receipt_raw.get("platform") != platform
                        or cand_receipt_raw.get("mode") != mode
                        or cand_receipt_raw.get("options") != opts
                    ):
                        continue
                    mm = cand_receipt_raw.get("minimap2") or {}
                    if mm.get("version") != mapper_identity["version"] or mm.get("sha256") != mapper_identity["sha256"]:
                        continue
                    cand_baseline_sha = (cand_receipt_raw.get("baseline_fasta") or {}).get("sha256")
                    cand_baseline_raw = (cand_receipt_raw.get("baseline_fasta") or {}).get("path")
                if not isinstance(cand_baseline_sha, str) or len(cand_baseline_sha) != 64:
                    continue
                # N3: if the historical Step3 baseline moved/vanished/was replaced at its old path,
                # skip this sibling cleanly and fall back to fresh classification against Step4's baseline.
                cand_b3_path = Path(cand_baseline_raw) if isinstance(cand_baseline_raw, str) and cand_baseline_raw else None
                if cand_b3_path is None or cand_b3_path.is_symlink() or not cand_b3_path.is_file():
                    continue
                try:
                    if sha256_file(cand_b3_path) != cand_baseline_sha:
                        continue
                except OSError:
                    continue
                ok, reason = verify_step3_to_step4_ancestry(
                    baseline_resolved,
                    cand_baseline_sha,
                    step3_baseline=cand_b3_path,
                    step3_depth_summary=(cand_receipt_raw or {}).get("depth_summary"),
                )
                if not ok:
                    continue
                # Candidate matches ancestry + policy + motif + intact B3: fail-closed verify cache integrity!
                _verify_dir_no_symlinks(cand)
                if receipt_path.is_symlink() or not receipt_path.is_file():
                    raise ToolError(f"missing Step3 read-subtraction receipt: {receipt_path}")
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    if receipt.get("mode") != mode or receipt.get("options") != opts:
                        raise ValueError("Step3 read-subtraction options mismatch")
                    if (receipt.get("baseline_fasta") or {}).get("sha256") != cand_baseline_sha:
                        raise ValueError("Step3 read-subtraction baseline digest mismatch")
                    read_sub.verify(receipt, platform=platform, parent=parent_fasta, baseline=cand_b3_path)
                except Exception as exc:
                    raise ToolError(f"Step3 read-subtraction cache verification failed: {exc}") from exc
                if saved_binding is not None and saved_binding.get("receipt_sha256") != sha256_file(receipt_path):
                    raise ToolError(f"Step3 read-subtraction cache binding tampered: {binding_path}")
                return _entry_from_receipt(
                    sub_dir=cand,
                    sub_key=cand.name,
                    receipt=receipt,
                    receipt_path=receipt_path,
                    cache_hit=True,
                    reused_from_step3=True,
                    reuse_reason=reason,
                )

        # 3. Cache miss: run ReadSubtraction once, publish atomically, seal 0o444.
        sub_root.mkdir(parents=True, exist_ok=True)
        read_sub.run(
            parent_fasta,
            baseline_resolved,
            platform,
            sub_dir,
            mode=mode,
            threads=threads,
            seed_len=seed_len,
            edge=edge,
            motif=motif_norm,
            min_gap_dist=min_gap_dist,
            tel_n=tel_n,
            tel_r=tel_r,
            tel_mm=tel_mm,
        )
        receipt_path = sub_dir / "read-subtraction.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        read_sub.verify(receipt, platform=platform, parent=parent_fasta, baseline=baseline_resolved)
        binding_payload = {
            "schema": CACHE_SCHEMA,
            "binding": key_binding,
            "receipt_sha256": sha256_file(receipt_path),
        }
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=sub_dir, prefix=".cache-binding.", delete=False
        ) as handle:
            tmp_binding = Path(handle.name)
            try:
                handle.write(json.dumps(binding_payload, sort_keys=True, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                os.replace(tmp_binding, sub_dir / "cache-binding.json")
            finally:
                tmp_binding.unlink(missing_ok=True)
        _set_readonly_tree(sub_dir)
        return _entry_from_receipt(
            sub_dir=sub_dir,
            sub_key=sub_key,
            receipt=receipt,
            receipt_path=receipt_path,
            cache_hit=False,
            reused_from_step3=False,
        )


def prepare_read_subtraction_for_conversions(
    conversions: dict,
    baseline: Path,
    *,
    mode: str = "off",
    threads: int = 1,
    policy: dict | None = None,
    motif: str | None = None,
    edge: int = 500,
    min_gap_dist_hifi: int | None = None,
    min_gap_dist_ont: int | None = None,
    tel_n: int = 100,
    tel_r: float = 0.6,
    tel_mm: int = 0,
    allow_step3_reuse: bool = False,
) -> dict[str, dict]:
    """Run or reuse cached ReadSubtraction for every platform in ``conversions``."""
    if mode == "off" or not conversions:
        return {}
    results: dict[str, dict] = {}
    for kind, conversion in conversions.items():
        if kind not in ("hifi", "ont"):
            continue
        min_gap_dist = min_gap_dist_hifi if kind == "hifi" else min_gap_dist_ont
        entry = prepare_read_subtraction(
            conversion,
            baseline,
            kind,
            mode=mode,
            threads=threads,
            policy=policy,
            motif=motif,
            edge=edge,
            min_gap_dist=min_gap_dist,
            tel_n=tel_n,
            tel_r=tel_r,
            tel_mm=tel_mm,
            allow_step3_reuse=allow_step3_reuse,
        )
        if entry is not None:
            results[kind] = entry
    return results
