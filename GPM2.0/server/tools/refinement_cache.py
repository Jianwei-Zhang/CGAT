"""Reuse only complete, content-verified refinement publications/staging results.

Missing or changed artifacts are not a cache hit. Completed native phase recovery
is handled separately by refinement_native_checkpoint.py; this module never treats
an orphan native directory, a zero exit code or a timestamp as completion proof.
"""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import re
import sys

try:
    from workspace_layout import automatic_dir, TOOL_DIRECTORIES, WorkspaceLayout, workspace_join
    from post_lgz_degap import digest
    from project_minimap import project_policy
    from refinement_tools import load_lock, validate_runtime, fingerprint, equivalent_tool_runtime_sha256s
    from refinement_recipes import select_reads, filtered_options
    from refinement_degap import ADAPTER_FILES as DEGAP_FILES
    from refinement_presets import effective as effective_degap
    from refinement_native import ADAPTER_FILES as NATIVE_FILES
    from runtime_verification import (
        fast_digest,
        load_donor_freeze_seal,
        load_stage_checkpoint_seal,
        verify_sealed_file,
    )
except ModuleNotFoundError:
    from .workspace_layout import automatic_dir, TOOL_DIRECTORIES, WorkspaceLayout, workspace_join
    from .post_lgz_degap import digest
    from .project_minimap import project_policy
    from .refinement_tools import load_lock, validate_runtime, fingerprint, equivalent_tool_runtime_sha256s
    from .refinement_recipes import select_reads, filtered_options
    from .refinement_degap import ADAPTER_FILES as DEGAP_FILES
    from .refinement_presets import effective as effective_degap
    from .refinement_native import ADAPTER_FILES as NATIVE_FILES
    from .runtime_verification import (
        fast_digest,
        load_donor_freeze_seal,
        load_stage_checkpoint_seal,
        verify_sealed_file,
    )

# Pre-Phase-3, pre-TGS-speedup, pre-DEGAP-terminal-N-fix, and pre-LR-speedup hashes
# for adapter files whose already-completed publications remain scientifically valid,
# preserving refinement cache hits on live workspaces (e.g. completed DEGAP/quarTeT/LR/TGS runs on 180).
_COMPAT_ADAPTER_SHAS = {
    "refinement_read_subtraction.py": frozenset({
        "5b84e851073f9130b54517ddab31a5317946af7227b0e62bab591326065b948d",
    }),
    "refinement_tgs_units.py": frozenset({
        "21e611b504c175c3a5b5bacd88033a800359d0d444a2df97a3366bcb6ed6eebc",
    }),
    "refinement_degap.py": frozenset({
        "1c2456042f1df6264943df582ea3ce6c0b75f26bfea1632c00083b431abb8e87",
        "df23875040736c4928fe4ec77f793a704e1598ed8944fee26bb4f692160d7755",
    }),
    "refinement_degap_units.py": frozenset({
        "029f2dcb35c49a5397d52b4e60032d7b98bd7aade67ff9e1d80d471d86eae749",
        "251258c9339ff719429292d1a356c03a2698a52c37849f8b7ce326bde57f96d9",
        "d225f76a69aea16a2b04928c38a2f4ed4006b8577ecf1fee13f6865fc65577e4",
        "afd8f8714ea192f0b3487b1302e17bca5a3b2592a3780360cd04ca44e785c06c",
    }),
    "refinement_lr_units.py": frozenset({
        "96812685c792e96853d14f53aa10e6a1723ed361c17055d6bbf3a96d42c62bbf",
    }),
    "refinement_native_checkpoint.py": frozenset({
        "6ae005fe6281952050ed26e91d8f6b260099e742467e39ca1607c51f8bf6bf44",
    }),
    "refinement_reads.py": frozenset({
        "9185dc6496a06a4b0287e2f5c1083b92d74b372749dbd447f0ea49d57c1d02f1",
        "83c292e3f0e4664ac71a4f17445f0d9547fb0993dbbee3b2cf190761244e3954",
        "3bc7d26007d4de9198b94207c3a6478df1ef413f56584ea71f45617248a8b76e",
        "b2d0914bee73ab4c89898d5fe5a6a7686d6dc98bacaf64b36436008b85a04691",
    }),
    "refinement_recipes.py": frozenset({
        "dc2af1392814d1dd881c3863bb1d9e44514efcb9a97f88d6e0598369cb4ccaef",
        "d5596ae7d5dc053a78af64e565dc35787d8409940ef992abd43c02251d0bf8b6",
        "c562e5c1743065dc256f4af6443134de6e3c2bd0f8f7af1ba089825d9c2639e6",
    }),
    "refinement_native.py": frozenset({
        "5eb25680e26e610e43029fbdb69423fc5fd940e6acfe339a24497ce878200bd1",
        "f611209eed9f529f9f43bdd4bdd7b9f1ee73b6ea4d0d68a548aa9d815d84781e",
        "9017a9f29db75410063ce146c0aa63a448705dba21b6c5247245727c776fa54e",
        "1c91beb7449610ba35116be1db9f57dca8a2e0a087dd1aeb13d8fd085cb73333",
    }),
    "refinement_native_formats.py": frozenset({
        "4e8acf285832e21a2b571e1b50377d98207722ba0376bc857d6f6afc2f4feb61",
        "83e51328803c5a131bc3cadc9ee0be691a08b4d1acacf30c89404257ede2ac12",
    }),
    "refinement_presets.py": frozenset({
        "f2625c6c950013659479a90a82e4454bb888f5a05ba551ba39de27e18258f2f2",
        "6d3016b80c0231158b89fc04b7811166b94d5859dfedf932bf48d82b0f530071",
        "93a68f13c4ab802fc0cb0c25bc712fe4fdf96ec2456bc8492cc6abd7cd9f2dac",
    }),
}

# Pre-16263207 (DEGAP terminal-N-run skip lock bump) runtime receipt SHAs whose
# tgsgapcloser/quartet binaries are bit-identical and completed DEGAP runs remain valid.
_COMPAT_RUNTIME_SHAS = {
    "degap": frozenset({
        "ef81e8ff40d8e559596b9e7bf1d3a3fbe364ed29fa350a90143cb10443178433",
        "d4131b330e56e5643568dfbf07ef9d8d803fefb5e6c7d4c9835097ce1dc3b060",
    }),
    "tgsgapcloser": frozenset({
        "dbed70423757b07c6889aa0f5297a045bcee9eebdd3388cc30a123e2693910b9",
    }),
    "quartet": frozenset({
        "c8958e7583752908828d1ec505b1f5e7f3f729b20643021d36d738e62c4ed7b2",
    }),
}

_COMPAT_TOOL_REVISIONS = {
    "degap": frozenset({
        "f33576f6b0f3ed74470233bcc563be6d1ffa392a",
        "be9e063bfe2559ae9d40772aa5983d41e7d58a7e",
        "30cd82a51b6ec8597db3687bbafacc0f283a2c35",
    }),
}

_LEGACY_DEGAP_LOCK_PARAMETERS = {
    "junction_policy": "bounded-read-backed-v4",
    "max_flank_replacement_bp": 2000,
}


def _locked_recipe_matches(root, tool, selected_reads, recipe, execution, definition):
    if recipe.get("version") != definition["version"]:
        return False
    if tool == "degap":
        return recipe.get("lock_parameters", _LEGACY_DEGAP_LOCK_PARAMETERS) == definition.get("parameters", {})
    skipped = execution.get("native_outcome") in {"no_remaining_gaps", "no_eligible_gaps"}
    if skipped:
        if recipe.get("parameters") != definition.get("parameters", {}):
            return False
        if "packaging_patches" in recipe and recipe["packaging_patches"] != definition.get("patches", []):
            return False
        if tool == "lrgapcloser" and "driver_patch" in recipe and recipe["driver_patch"] != definition.get("driver_patch"):
            return False
        return True
    if recipe.get("packaging_patches", []) != definition.get("patches", []):
        return False
    if tool == "lrgapcloser":
        if recipe.get("driver_patch") != definition.get("driver_patch"):
            return False
        expected_params = dict(definition.get("parameters", {}))
    elif tool == "quartet":
        fraction = project_policy(root).get("minimap_filter")
        expected_params = dict(definition.get("parameters", {}))
        if fraction:
            expected_params["minimap"] = filtered_options(expected_params.get("minimap", "-x asm5"), fraction)
    elif tool == "tgsgapcloser":
        fraction = project_policy(root).get("minimap_filter")
        mode = selected_reads["mode"]
        expected_params = dict(definition.get("parameters", {}))
        mode_params = dict(expected_params[mode])
        mode_params["minimap"] = filtered_options(mode_params["minimap"], fraction)
        expected_params[mode] = mode_params
    else:
        expected_params = dict(definition.get("parameters", {}))
    return recipe.get("parameters") == expected_params


def checked_artifact(root, relative, expected):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
        return False
    path = root / relative
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        return False
    return verify_sealed_file(path, expected)


def validate_candidate(root, tool, groups, directory, runtime, lock, *, prefix=None):
    try:
        provenance_file = directory / "provenance.json"
        if provenance_file.is_symlink() or not provenance_file.resolve().is_relative_to(root):
            return None
        provenance = json.loads(provenance_file.read_text())
        if provenance.get("schema") != "cgat.refinement-publication" or provenance.get("schema_version") != 1 or provenance.get("tool") != tool:
            return None
        run_id = provenance.get("run_id")
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            return None
        marker = automatic_dir(root, tool) / "02_jobs" / run_id / "invocation.json"
        state = json.loads(marker.read_text())
        if digest(provenance_file) != state.get("provenance_sha256"):
            return None
        if provenance.get("status") not in {"completed", "completed_zero_accepted", "native_no_candidates", "native_no_eligible_gaps", "native_no_eligible_flanks", "native_no_remaining_gaps"}:
            return None
        execution = provenance["execution"]
        if (state.get("status") not in {"staged", "published"} or state.get("tool") != tool or state.get("run_id") != run_id
                or execution.get("status") != "success" or execution.get("tool") != tool or execution.get("run_id") != run_id):
            return None
        recipe = execution["recipe"]
        if fingerprint(recipe) != execution.get("recipe_sha256") or state.get("recipe_sha256") != execution["recipe_sha256"]:
            return None
        definition = lock["tools"][tool]
        recorded_runtime = recipe.get("runtime_sha256")
        recorded_revision = recipe.get("revision")
        resolved_prefix = Path(prefix or getattr(runtime, "_prefix", None) or sys.prefix).resolve()
        accepted_runtimes = (
            equivalent_tool_runtime_sha256s(resolved_prefix, runtime, tool)
            | _COMPAT_RUNTIME_SHAS.get(tool, frozenset())
        )
        selected_reads = select_reads(tool, groups)
        if (recipe.get("name", recipe.get("schema")) != definition["recipe"]
                or (recorded_revision != definition["revision"] and recorded_revision not in _COMPAT_TOOL_REVISIONS.get(tool, ()))
                or recorded_runtime not in accepted_runtimes
                or not _locked_recipe_matches(root, tool, selected_reads, recipe, execution, definition)):
            return None
        if tool == "degap" and recipe.get("extension_parameters") != effective_degap(root):
            return None
        if tool in {"tgsgapcloser", "lrgapcloser"}:
            flank_env = "CGAT_TGS_WINDOW_FLANK_BP" if tool == "tgsgapcloser" else "CGAT_LR_WINDOW_FLANK_BP"
            win_key = "tgs_windows" if tool == "tgsgapcloser" else "lr_windows"
            raw_flank = os.environ.get(flank_env)
            if raw_flank is not None and raw_flank.strip():
                want_flank = int(raw_flank.strip())
                rec_win = recipe.get(win_key)
                if want_flank == 0 and rec_win is not None:
                    return None
                if want_flank > 0 and isinstance(rec_win, dict) and rec_win.get("flank_bp") != want_flank:
                    return None
            raw_sub = os.environ.get("CGAT_DEGAP_READ_SUBTRACTION")
            if raw_sub is not None and raw_sub.strip():
                want_sub = raw_sub.strip().lower()
                rec_sub = recipe.get("read_subtraction")
                if want_sub == "off" and rec_sub:
                    return None
                if want_sub in ("shadow", "auto") and isinstance(rec_sub, dict):
                    if any(row.get("mode") != want_sub for row in rec_sub.values() if isinstance(row, dict)):
                        return None
            if tool == "lrgapcloser":
                raw_prefilter = os.environ.get("CGAT_LR_WINDOW_READ_PREFILTER")
                if raw_prefilter is not None and raw_prefilter.strip().lower() in {"0", "off", "false", "no"}:
                    if recipe.get("lr_read_prefilter"):
                        return None
        names = DEGAP_FILES if tool == "degap" else NATIVE_FILES
        if set(recipe.get("adapter_sources", {})) != set(names):
            return None
        for name in names:
            recorded = recipe["adapter_sources"][name]
            current = digest(Path(__file__).parent / name)
            if current != recorded and recorded not in _COMPAT_ADAPTER_SHAS.get(name, ()):
                return None
        baseline_path = workspace_join(root, "metadata/grt_final_path.json")
        baseline = json.loads(baseline_path.read_text())
        q4_path = workspace_join(root, baseline["q4_relpath"])
        q4_stamp = None
        fin_seal = load_stage_checkpoint_seal(root, "finalize")
        if fin_seal is not None:
            q4_stamp = fin_seal.get("output_stamps", {}).get(baseline["q4_relpath"])
        if q4_stamp is None:
            try:
                base_rec = json.loads((root / ".runtime/refinement/lgz_baseline.json").read_text())
                if base_rec.get("fasta_sha256") == recipe.get("baseline_sha256"):
                    q4_stamp = base_rec.get("fasta_stat")
            except (OSError, ValueError):
                pass
        if (digest(baseline_path) != recipe.get("baseline_final_path_sha256")
                or not verify_sealed_file(q4_path, recipe.get("baseline_sha256"), stamp=q4_stamp)):
            return None
        if baseline.get("backbone_mode") == "user_supplied":
            from backbone_refinement import binding
            if provenance.get("backbone_admission") != binding(root): return None
        selection = selected_reads["selected"]
        requested = [(kind, path) for kind in ("hifi", "ont") for path in selection[kind]]
        saved = recipe.get("reads", [])
        if requested != [(row["technology"], row["path"]) for row in saved]:
            return None
        for row in saved:
            if row.get("not_consumed"):
                if execution.get("native_executed") is not False or not Path(row["path"]).is_file():
                    return None
            else:
                expected_read = row.get("sha256")
                read_path = Path(row["path"])
                if isinstance(expected_read, str) and expected_read.startswith("stat:"):
                    if fast_digest(read_path) != expected_read:
                        return None
                elif not verify_sealed_file(read_path, expected_read):
                    return None
        required = {"assembly.fa", "final_path.json", "sources.tsv", "remaining_gaps.tsv"}
        if set(provenance.get("artifacts", {})) != required:
            return None
        if not all(checked_artifact(directory, path, sha) for path, sha in provenance["artifacts"].items()):
            return None
        artifacts = execution.get("artifacts")
        if not isinstance(artifacts, dict) or not artifacts or not all(checked_artifact(root, path, sha) for path, sha in artifacts.items()):
            return None
        with (directory / "sources.tsv").open(newline="") as stream:
            sources = list(csv.DictReader(stream, delimiter="\t"))
        sources += provenance.get("trace_sources", [])
        if not recipe.get("baseline_source_files"):
            return None
        sources += recipe["baseline_source_files"]
        donor_stamps = {}
        donor_seal = load_donor_freeze_seal(root)
        if donor_seal is not None:
            donor_stamps.update(donor_seal.get("input_stamps") or {})
            donor_stamps.update(donor_seal.get("output_stamps") or {})
        for source in sources:
            if source["path_scope"] == "workspace":
                path = workspace_join(root, source["fasta_path"])
                stamp = donor_stamps.get(source["fasta_path"])
            elif source["path_scope"] == "external" and Path(source["fasta_path"]).is_absolute():
                path = Path(source["fasta_path"])
                stamp = None
            else:
                return None
            if not verify_sealed_file(path, source["fasta_sha256"], stamp=stamp):
                return None
        final = json.loads((directory / "final_path.json").read_text())
        if (final.get("schema") != "cgat.refined-final-path" or final.get("schema_version") != 1 or final.get("tool") != tool
                or final.get("recipe_sha256") != execution["recipe_sha256"] or final.get("baseline") != provenance["baseline"]):
            return None
        return {"tool": tool, "run_id": run_id, "staging": str(directory), "provenance": provenance, "cache_hit": True}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def find_completed(root, tool, groups, *, prefix=None):
    root = Path(root).resolve()
    code = TOOL_DIRECTORIES[tool]
    published = WorkspaceLayout.detect(root).path(f"05_final/{code}")
    candidates = ([published] if (published / "provenance.json").is_file() else [])
    candidates += [path.parent for path in sorted((root / ".runtime/refinement" / code).glob("*/final/provenance.json"))]
    if not candidates:
        return None
    lock = load_lock()
    runtime = validate_runtime(prefix=prefix, lock=lock, tool=tool)
    # Prefer the already published matching result; otherwise choose a stable
    # matching receipt. Never rank by gap count, genome size or apparent quality.
    for directory in candidates:
        result = validate_candidate(root, tool, groups, directory, runtime, lock, prefix=prefix)
        if result:
            result["already_published"] = False
            if directory == published:
                try:
                    try:
                        from refinement_commit import current_publication
                    except ModuleNotFoundError:
                        from .refinement_commit import current_publication
                    receipt = current_publication(root, tool)
                    result["already_published"] = receipt is not None and receipt["run_id"] == result["run_id"]
                except (OSError, ValueError, KeyError):
                    # Still a verified native/admission result, but not a final
                    # three-area publication. The runner must recover/publish.
                    pass
            return result
    return None
