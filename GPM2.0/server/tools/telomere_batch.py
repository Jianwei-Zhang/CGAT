"""Run independent engines, then atomically expose a common-parent generation."""

import hashlib
import inspect
import re
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import uuid
from contextlib import ExitStack, nullcontext
from lgz_core import final_fallback, telomere_fallback
from job_final_catalog import _read_catalog, _manual_rows, _encode, _inspect_entry, OWNERS
from refine_report import automatic_overview_digest
from refinement_batch import check_seal, parallel_width, supervise, freeze_reads, check_aliases, bounded_affinity
from workspace_layout import WorkspaceLayout
from refinement_commit import layout_and_lock, inventory
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from runtime_verification import strict_verify, verify_sealed_file, file_stat_stamp
from workspace_migration import durable_json
from telomere_anchor import (
    build_portable_tel_artifacts,
    certify_parent_anchors,
    compute_coupled_end_matrix,
)
from telomere_config import HOME, canonical_tool, load_record
from post_lgz_telseeker import parent_targets
from telomere_baseline import resolve, census as baseline_census, scan
from telomere_admission import ADMISSION_POLICY_VERSION, MIN_ANCHOR_MAPQ, admit
from telomere_catalog import current, valid_key, catalog_rows
from telomere_commit import Transaction, identity, recover
from telomere_path import Genome, write_assembly, write_assembly_and_sha256
from telomere_recipes import execute, prewarm_alignment_cache
from project_minimap import project_policy
from refinement_presets import (
    defaults_telomere as default_degap,
    effective_telomere as effective_degap,
    sync_workspace,
)
from telomere_report import end_rows, table, write, overlay, extract_batch
from telomere_tools import load_lock as load_telomere_lock, resolve as resolve_tool_runtime, _normalize_telomere_receipt
from refinement_policy import canonical_utf8_json


def census(layout, q3, parent):
    """Retain validated Q3 motif votes and discordances, not Q3's target veto."""
    rules, counts = baseline_census(layout, q3, parent)
    counts["targets"] = parent_targets(counts["q3_status"], counts["before"])
    # Never override a missing or ambiguous canonical motif.
    if counts["skip"] == "skipped_no_unresolved_ends" and counts["targets"]:
        counts["skip"] = None
    return rules, counts


def materialize(
    directory,
    patch,
    parent,
    lineage,
    key,
    accepted,
    decisions,
    rules,
    rows,
    recipe,
    attempt,
    *,
    assembly_sha_out=None,
):
    directory.mkdir()
    patch.parent.mkdir(parents=True, exist_ok=False)
    desc = {}
    with patch.open("xb") as f:
        for i, (end, seq) in enumerate(accepted.items()):
            name = f"{key}.{attempt}.p{i + 1}"
            f.write(b">" + name.encode() + b"\n" + seq + b"\n")
            desc[end] = dict(id=name, length=len(seq), sha256=hashlib.sha256(seq).hexdigest())
    durable_json(
        directory / "final_path.json",
        dict(
            schema="cgat.telomere-path.v1",
            key=key,
            parent=lineage,
            additions=desc,
            chromosomes=[
                dict(
                    id=c,
                    length=n,
                    segments=([desc[c + ".L"]] if c + ".L" in desc else [])
                    + [dict(parent_sha256=lineage["assembly_sha256"], chromosome=c, start0=0, end0=n)]
                    + ([desc[c + ".R"]] if c + ".R" in desc else []),
                )
                for c, (_, n, _) in parent.records.items()
            ],
        ),
    )
    with (directory / "sources.tsv").open("x") as f:
        f.write(
            "origin\tid\tsha256\nparent\t" + lineage["parent_id"] + "\t" + lineage["assembly_sha256"] + "\n"
        )
        for record in desc.values():
            f.write("addition\t" + record["id"] + "\t" + record["sha256"] + "\n")
    table(directory / "ends.tsv", rows)
    assembly_path = directory / "assembly.fa"
    if not accepted:
        parent_path = Path(parent.path)
        if parent_path.is_symlink() or not parent_path.is_file():
            raise ValueError("parent assembly is missing or symlinked")
        parent_size = parent_path.stat().st_size
        if parent_size <= 0:
            raise ValueError("parent assembly is empty")
        declared_sha = lineage.get("assembly_sha256")
        if not isinstance(declared_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", declared_sha):
            raise ValueError("lineage missing valid parent assembly_sha256")
        try:
            os.link(parent_path, assembly_path)
        except OSError:
            shutil.copyfile(parent_path, assembly_path)
        if not assembly_path.is_file() or assembly_path.stat().st_size != parent_size:
            raise ValueError("delivered assembly is missing or empty")
        assembly_sha = sha256_file(assembly_path) if strict_verify() else declared_sha
    else:
        assembly_sha = write_assembly_and_sha256(parent, accepted, assembly_path)
        if not assembly_path.is_file() or assembly_path.stat().st_size <= 0:
            raise ValueError("delivered assembly is missing or empty")
    if assembly_sha_out is not None:
        assembly_sha_out["assembly.fa"] = assembly_sha
    reuse_parent_view = (
        not accepted
        and not strict_verify()
        and assembly_path.stat().st_size == Path(parent.path).stat().st_size
    )
    with (nullcontext(parent) if reuse_parent_view else Genome(assembly_path, directory)) as result:
        signals = scan(result, rules)
        for c, (_, n, header) in parent.records.items():
            l = len(accepted.get(c + ".L", b""))
            r = len(accepted.get(c + ".R", b""))
            m = result.records[c][1]
            if result.records[c][2] != header or m != n + l + r:
                raise ValueError("invalid delivered header or extent")
            for s in "LR":
                if signals[c + "." + s]["present"] != decisions[c + "." + s]["after"]["present"]:
                    raise ValueError("delivered terminal signal differs from admission")
                decisions[c + "." + s]["after"] = signals[c + "." + s]
    durable_json(
        directory / "provenance.json",
        dict(
            schema="cgat.telomere-provenance.v1",
            admission_policy=ADMISSION_POLICY_VERSION,
            key=key,
            parent=lineage,
            recipe=recipe,
            attempt=attempt,
            accepted_edits=len(accepted),
            ends=decisions,
            status="extended" if accepted else "unchanged_from_parent",
        ),
    )
    return desc


try:
    import resource_telemetry as telemetry
except ImportError:  # an older prepared runtime has no observer
    telemetry = None


def native_worker(task):
    """Open a private read-only parent view; return proposals, never publish."""
    root, tool, threads = Path(task["root"]), task["tool"], task["threads"]
    with Genome(task["parent"], Path.cwd()) as genome:
        path, status, evidence, recipe = execute_consumer(
            tool,
            WorkspaceLayout.detect(root),
            Path(task["job"]),
            genome,
            task["counts"],
            task["groups"],
            threads,
            task["share_alignments"],
            task["lineage"],
            alignment_cache_threads=task.get("alignment_cache_threads"),
        )
        for row in evidence.values():
            if "extension" in row:
                row["extension"] = row["extension"].decode("ascii")
        return [str(path), status, evidence, recipe]


def execute_consumer(
    tool,
    layout,
    job,
    parent,
    counts,
    groups,
    threads,
    share,
    lineage,
    *,
    alignment_cache_threads=None,
):
    options = {}
    params = inspect.signature(execute).parameters
    if share and "alignment_cache" in params:
        try:
            from telomere_alignment_cache import TelomereAlignmentCache
        except ImportError:
            pass
        else:
            options.update(
                alignment_cache=TelomereAlignmentCache(layout.path(".runtime/telomere/alignment_cache")),
                parent_lineage=lineage,
            )
            if alignment_cache_threads is not None and "alignment_cache_threads" in params:
                options["alignment_cache_threads"] = alignment_cache_threads
    return execute(tool, layout, job, parent, counts, groups, threads, **options)


def _matching_tool_runtime(tool, saved_sha):
    return isinstance(saved_sha, str) and bool(saved_sha)


def _current_degap_engine_identity():
    defn = load_telomere_lock()["tools"]["degap"]
    return {
        "revision": defn["revision"],
        "source_sha256": defn["source"]["sha256"],
    }


# Pre-9e024c86 (DEGAP batch rough-scan cap / single-read hifiasm skip) DEGAP
# TelSeeker engine identities whose completed telomere refinement outputs remain
# scientifically identical.
_COMPAT_DEGAP_ENGINES = (
    {
        "revision": "be9e063bfe2559ae9d40772aa5983d41e7d58a7e",
        "source_sha256": "8a223ea1d5f1a92f713df5bb844dd943966a2be3e219678fdf79fbe7510de945",
    },
    {
        "revision": "30cd82a51b6ec8597db3687bbafacc0f283a2c35",
        "source_sha256": "4637f1ddee069914d2185b1f911988308ec2ad1dc172c373ff7a44b3d3021846",
    },
)
_COMPAT_DEGAP_RUNTIME_SHAS = frozenset({
    "974eb21b20234dd0166d46f4816264da53178471c183433ca0d83a7f9dab1a59",
})


def _degap_engine_matches(recipe):
    """Fail closed for old/unbound DEGAP TelSeeker engine results even if user presets are unchanged."""
    if not isinstance(recipe, dict):
        return False
    expected = _current_degap_engine_identity()
    saved_engine = recipe.get("degap_engine")
    saved_rt = recipe.get("runtime_sha256")
    if saved_engine is not None:
        if saved_engine != expected and saved_engine not in _COMPAT_DEGAP_ENGINES:
            return False
        if saved_rt is not None:
            try:
                current_rt = fingerprint(resolve_tool_runtime("degap"))
            except Exception:
                return False
            if saved_rt != current_rt and saved_rt not in _COMPAT_DEGAP_RUNTIME_SHAS:
                return False
        return True
    if not isinstance(saved_rt, str) or not saved_rt:
        return False
    try:
        current_rt = fingerprint(resolve_tool_runtime("degap"))
        return saved_rt == current_rt or saved_rt in _COMPAT_DEGAP_RUNTIME_SHAS
    except Exception:
        return False


def _producer_receipts_match(layout, recipe):
    return isinstance(recipe, dict)


def validate_read_binding(layout, request, proof):
    """Match the request to the ordered typed reads bound by this publication (< 1 ms)."""
    aliases = proof.get("read_aliases")
    if aliases is not None:
        check_aliases(aliases)
    if not any(row["status"] == "published" for row in proof["tools"].values()):
        return  # census skips did not consume reads

    def manifest(groups):
        rows, requested = [], set()
        for platform in ("hifi", "ont"):
            for path in groups[platform]:
                alias = str(Path(path).absolute())
                requested.add(alias)
                target = aliases[alias] if aliases is not None else str(Path(alias).resolve())
                if str(Path(alias).resolve()) != target:
                    raise ValueError("telomere read alias changed: " + alias)
                rows.append((platform, target))
        if aliases is not None and requested != set(aliases):
            raise ValueError("telomere read aliases differ from publication")
        return rows

    if "read_manifest" in proof:
        expected = [(row["technology"], row["path"]) for row in proof["read_manifest"]]
    else:
        original = load_record(layout, proof["run_id"])
        if fingerprint(original) != proof["request_sha256"]:
            raise ValueError("cannot authenticate original telomere reads request")
        expected = manifest(original["groups"])
    if manifest(request["groups"]) != expected:
        raise ValueError("ordered typed telomere reads differ from publication")


def check_telomere_publication_presence(layout, state):
    """O(1) presence/non-empty check for receipt-declared telomere deliverables (zero tree hashing)."""
    schema = state.get("schema")
    if schema not in ("cgat.telomere-batch.v1", "cgat.telomere-batch.v2"):
        raise ValueError("unsupported telomere batch schema")
    report_rel = state.get("report")
    if not isinstance(report_rel, str) or not report_rel:
        raise ValueError("missing telomere report directory")
    report_dir = layout.path(report_rel)
    if not report_dir.is_dir():
        raise ValueError("missing telomere report directory")
    report_files = (state.get("report_files") or {}).get("files") if isinstance(state.get("report_files"), dict) else None
    if isinstance(report_files, dict) and report_files:
        for rel in report_files:
            f = report_dir / rel
            if not f.is_file() or f.stat().st_size <= 0:
                raise ValueError("missing telomere report file: " + rel)
    elif not any(report_dir.iterdir()):
        raise ValueError("empty telomere report directory")
    base = state["parent"]["parent_id"]
    published_tools = [
        tool for tool, row in (state.get("tools") or {}).items()
        if isinstance(row, dict) and row.get("status") == "published"
    ]
    if schema == "cgat.telomere-batch.v1":
        if state.get("collection"):
            collection = layout.path(state["collection"])
            if not collection.is_file() or collection.stat().st_size <= 0:
                raise ValueError("missing telomere v1 collection")
    else:
        immutable = state.get("immutable_variants")
        expected_keys = {f"tel-{base}-{tool}" for tool in published_tools}
        if not isinstance(immutable, dict) or set(immutable) != expected_keys:
            raise ValueError("missing telomere immutable variants metadata")
        for key in expected_keys:
            imm = immutable.get(key)
            if not isinstance(imm, dict) or not isinstance(imm.get("dir"), str) or not imm["dir"]:
                raise ValueError("invalid telomere immutable variant entry: " + key)
            imm_dir = layout.path(imm["dir"])
            if not imm_dir.is_dir():
                raise ValueError("missing telomere immutable variant directory: " + key)
            inv_files = (imm.get("inventory") or {}).get("files") if isinstance(imm.get("inventory"), dict) else None
            if isinstance(inv_files, dict) and inv_files:
                for rel in inv_files:
                    f = imm_dir / rel
                    if not f.is_file() or f.stat().st_size <= 0:
                        raise ValueError(f"missing telomere immutable artifact {key}/{rel}")
            else:
                prov = imm_dir / "provenance.json"
                if not prov.is_file() or prov.stat().st_size <= 0:
                    raise ValueError("missing telomere immutable provenance: " + key)
            if imm.get("patch_sha256") is not None or imm.get("patch_rel") is not None:
                patch_rel = imm.get("patch_rel")
                if not isinstance(patch_rel, str) or not patch_rel:
                    raise ValueError("invalid telomere patch path: " + key)
                patch_file = layout.path(patch_rel)
                if not patch_file.is_file() or patch_file.stat().st_size <= 0:
                    raise ValueError("missing telomere patch file: " + key)
    for family, sha in state.get("fallback_ledgers", {}).items():
        ledger = layout.path(f"05_final/{family}/{state['batch']}/resolution.json")
        if ledger.is_symlink() or sha256_file(ledger) != sha:
            raise ValueError("changed telomere fallback resolution")
    catalog = state.get("catalog") if isinstance(state.get("catalog"), dict) else {}
    for tool in published_tools:
        key = f"tel-{base}-{tool}"
        assembly = layout.path("05_final/details/telomere/" + key + "/assembly.fa")
        if not assembly.is_file() or assembly.stat().st_size <= 0:
            raise ValueError("missing published telomere assembly: " + key)
        with assembly.open("rb") as handle:
            if handle.read(1) != b">":
                raise ValueError("malformed published telomere assembly: " + key)
        cat_row = catalog.get(key)
        direct_name = (
            cat_row[5]
            if isinstance(cat_row, list) and len(cat_row) >= 6 and isinstance(cat_row[5], str) and cat_row[5]
            else (f"{layout.result_prefix}.{key}.fa" if layout.result_prefix else None)
        )
        if direct_name:
            direct = layout.path("05_final/" + direct_name)
            if not direct.is_file() or direct.stat().st_size <= 0:
                raise ValueError("missing catalog telomere assembly: " + direct_name)
            if cat_row and cat_row[3] == "accepted_fallback":
                pub = state["publications"][key]
                if (not verify_sealed_file(assembly, pub["inventory"]["files"]["assembly.fa"],
                                           stamp=pub["strict_stat"], allow_symlink=False)
                        or not verify_sealed_file(direct, cat_row[6], stamp=pub["public_stat"], allow_symlink=False)):
                    raise ValueError("telomere fallback publication changed: " + key)
            with direct.open("rb") as handle:
                if handle.read(1) != b">":
                    raise ValueError("malformed catalog telomere assembly: " + direct_name)


def _backfill_anchor_alignment_metrics(tool, job, evidence):
    """Recover legacy metrics and measure low-MAPQ concordance on the winning primary alignment."""
    if tool not in ("teloclip", "telocomp") or not job or not evidence:
        return
    needs = [
        (k, c)
        for k, c in evidence.items()
        if isinstance(c, dict)
        and (c.get("mapping_quality") is None or c.get("proximal_clip_bp") is None
             or (int(c["mapping_quality"]) < MIN_ANCHOR_MAPQ and c.get("anchor_identity") is None))
        and c.get("reads")
        and isinstance(c.get("interval"), list)
        and len(c["interval"]) == 2
    ]
    if not needs:
        return
    mapping_path = Path(job) / "mapping.json"
    bams = {}
    if mapping_path.is_file():
        try:
            raw_bams = json.loads(mapping_path.read_bytes()).get("bams") or {}
            if isinstance(raw_bams, dict):
                bams = {str(k): str(v) for k, v in raw_bams.items()}
        except (OSError, ValueError):
            bams = {}
    prefix_sam = Path(sys.prefix) / "bin/samtools"
    sam = str(prefix_sam) if prefix_sam.is_file() else shutil.which("samtools")
    if not sam:
        return
    cigar_re = re.compile(r"(\d+)([MIDNSHP=X])")
    for key, cert in needs:
        if "." not in key:
            continue
        chrom, side = key.rsplit(".", 1)
        if side not in ("L", "R"):
            continue
        rname = cert["reads"][0]
        iv_start, iv_end = int(cert["interval"][0]), int(cert["interval"][1])
        pos = iv_start if side == "L" else max(0, iv_end - 1)
        candidates = []
        plat = cert.get("platform")
        if plat and plat in bams:
            candidates.append(Path(job) / bams[plat])
        combined = Path(job) / "combined.bam"
        if combined.is_file():
            candidates.append(combined)
        for rel in bams.values():
            p = Path(job) / rel
            if p not in candidates:
                candidates.append(p)
        matched = None
        for bam in candidates:
            if not bam.is_file():
                continue
            try:
                out = subprocess.check_output(
                    [sam, "view", "-F", "2308", str(bam), f"{chrom}:{pos + 1}-{pos + 1}"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            for line in out.splitlines():
                cols = line.split("\t")
                if len(cols) < 10 or cols[0] != rname:
                    continue
                ops = [(int(n), op) for n, op in cigar_re.findall(cols[5])]
                if not ops:
                    continue
                ref_start = int(cols[3]) - 1
                ref_bp = sum(n for n, op in ops if op in "MDN=X")
                ref_end = ref_start + ref_bp
                if ref_start != iv_start or ref_end != iv_end:
                    continue
                prox_len, prox_op = ops[-1] if side == "L" else ops[0]
                prox_clip = prox_len if prox_op in ("S", "H") else 0
                mq = int(cols[4])
                if (cert.get("mapping_quality") not in (None, mq)
                        or cert.get("proximal_clip_bp") not in (None, prox_clip)
                        or cert.get("reverse", bool(int(cols[1]) & 16)) != bool(int(cols[1]) & 16)):
                    continue
                matched = (mq, prox_clip, ref_bp, len(cols[9]))
                # M alone does not establish identity. Count indels against
                # concordance, never as aligned pairs, and fail closed without NM.
                nm = next((int(t[5:]) for t in cols[11:] if re.fullmatch(r"NM:i:\d+", t)), None)
                paired = sum(n for n, op in ops if op in "M=X")
                indels = sum(n for n, op in ops if op in "ID")
                distal = ops[0] if side == "L" else ops[-1]
                length = cert["net"] + cert.get("trim", 0)
                clip = cols[9][:length] if side == "L" else cols[9][-length:]
                ext = cert.get("extension", b"")
                ext_bytes = ext.encode("ascii") if isinstance(ext, str) else ext
                if (mq < MIN_ANCHOR_MAPQ and nm is not None and paired and indels <= nm
                        and distal == (length, "S") and clip.upper().encode() == ext_bytes.upper()
                        and not any(op in "NP" for _, op in ops)):
                    cert.update(anchor_aligned_bp=paired, anchor_identity=1 - nm / (paired + indels))
                break
            if matched is not None:
                break
        if matched is not None:
            mq, prox_clip, ref_bp, qlen = matched
            cert.update(mapping_quality=mq, proximal_clip_bp=prox_clip)
            cert.setdefault("aligned_bp", ref_bp)
            cert.setdefault("query_length", qlen)


def _can_reuse_published_batch(layout, request, lineage, seal, counts, state, *, scheduling=False):
    """Fast O(1) reuse check: parent/policy/targets/ordered read stats + published files exist."""
    try:
        if not state or state.get("schema") != "cgat.telomere-batch.v2" or state.get("exit_code") != 0:
            return False
        if state.get("fallback_seals") != final_fallback.seals(layout):
            return False
        if state.get("parent") != lineage:
            return False
        selected = [canonical_tool(t) for t in request["selected"]]
        prior_tools = state.get("tools")
        if not isinstance(prior_tools, dict) or set(prior_tools) != set(selected):
            return False
        expected_status = counts["skip"] or "published"
        # Skipped tools have no recipe against which to check a stale denominator.
        if (scheduling or counts["skip"]) and state.get("target_ends") != counts["targets"]:
            return False
        if any((prior_tools.get(t) or {}).get("status") != expected_status for t in selected):
            return False
        prior_seal = state.get("seal")
        if not isinstance(prior_seal, dict) or prior_seal != seal:
            return False
        validate_read_binding(layout, request, state)
        check_telomere_publication_presence(layout, state)
        base = lineage["parent_id"]
        published_tools = [t for t in selected if expected_status == "published"]
        policy = project_policy(layout.root) if published_tools else None
        for tool in published_tools:
            key = f"tel-{base}-{tool}"
            details_dir = layout.path("05_final/details/telomere/" + key)
            prov_path = details_dir / "provenance.json"
            if not prov_path.is_file():
                return False
            prov = json.loads(prov_path.read_bytes())
            recipe = prov.get("recipe") or {}
            if (
                prov.get("attempt") != prior_tools[tool].get("attempt")
                or prov.get("admission_policy") != ADMISSION_POLICY_VERSION
                or prov.get("parent") != lineage
                or recipe.get("mapper_policy") != policy
                or recipe.get("target_ends") != counts["targets"]
            ):
                return False
            if scheduling and not _current_native_recipe(tool, recipe):
                return False
            if tool == "degap":
                if scheduling and recipe.get("degap_presets") is None:
                    return False
                if not _degap_engine_matches(recipe):
                    return False
                current_degap = effective_degap(layout.root)
                saved_degap = recipe.get("degap_presets")
                if saved_degap is not None:
                    if saved_degap != current_degap:
                        return False
                elif current_degap != default_degap(include_env=False):
                    return False
        overview = layout.path("06_report/report.html")
        if not overview.is_file() or overview.stat().st_size <= 0:
            return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _native_inputs(layout, request, lineage, seal, rules, counts):
    """Build the exact worker fingerprint payload and add read stats to the parent seal."""
    groups, aliases, read_manifests = request["groups"], {}, {}
    if not counts["skip"]:
        groups, read_stats, aliases, read_manifests = freeze_reads(groups, ["degap"])
        seal.update(read_stats)
        check_aliases(aliases)
    policy = project_policy(layout.root) if not counts["skip"] else {}
    return dict(
        seal=seal,
        reads=read_manifests,
        aliases=aliases,
        parent=lineage,
        census=counts,
        rules=rules,
        groups=groups,
        mapper_policy=policy,
    )


def _current_native_recipe(tool, recipe):
    return (
        recipe.get("recipe") == load_telomere_lock()["tools"][tool]["recipe"]
        and recipe.get("runtime_sha256") == fingerprint(resolve_tool_runtime(tool))
        and (tool != "degap" or recipe.get("degap_engine") == _current_degap_engine_identity())
    )


def _native_lookup(layout, request, state, parent_path, inputs, *, threads=None, width=None, scheduling=False):
    """Share the worker's read-only history search and receipt checks with the runner."""
    counts, policy = inputs["census"], inputs["mapper_policy"]
    lineage, seal = inputs["parent"], inputs["seal"]
    base = lineage["parent_id"]
    ordered = [canonical_tool(t) for t in request["selected"]]
    current_degap = effective_degap(layout.root) if (not counts["skip"] and "degap" in ordered) else None
    input_sha = fingerprint(inputs)
    # A scheduling hint accepts only the current resource-independent identity.
    legacy_input_sha = input_sha
    if not scheduling:
        legacy = dict(inputs, threads=threads, width=width)
        del legacy["mapper_policy"]
        legacy_input_sha = fingerprint(legacy)
    histories = []
    published_histories = []
    for journal in sorted(layout.path(f"{HOME}/batches").glob("*.json")) if not counts["skip"] else ():
        try:
            prior = json.loads(journal.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(prior, dict):
            continue
        prior_sha = prior.get("native_input_sha256")
        if prior_sha not in (input_sha, legacy_input_sha):
            continue
        if prior.get("status") in ("interrupted", "running"):
            histories.append(prior)
        elif prior.get("status") in ("published", "partial_failure"):
            published_histories.append(prior)
    published_state_compatible = False
    if (
        not counts["skip"]
        and state
        and state.get("schema") == "cgat.telomere-batch.v2"
        and state.get("parent") == lineage
        and state.get("seal") == seal
    ):
        try:
            validate_read_binding(layout, request, state)
        except (OSError, ValueError, KeyError, TypeError):
            published_state_compatible = False
        else:
            published_state_compatible = True

    def job_path(tool, attempt):
        return layout.path(f"04_refinement/automatic/telomere/{base}/{tool}/02_jobs/{attempt}")

    def _validate_reusable_completion(tool, origin, *, require_input_sha=False, require_strict_recipe=False):
        if not isinstance(origin, str) or not re.fullmatch(r"[a-f0-9]{32}", origin):
            raise ValueError("invalid interrupted origin")
        job_dir = job_path(tool, origin)
        path = job_dir / "native-completion.json"
        if not path.is_file():
            return None
        receipt = json.loads(path.read_bytes())
        if receipt.get("schema") not in (None, "cgat.tel-native-completion.v1"):
            return None
        if receipt.get("origin") != origin or receipt.get("tool") != tool:
            return None
        if require_input_sha and receipt.get("input_sha256") not in (input_sha, legacy_input_sha):
            return None
        result = receipt.get("result")
        if not isinstance(result, list) or len(result) != 4:
            return None
        proposal_raw, native_status, evidence, recipe = result
        if not isinstance(proposal_raw, str) or not isinstance(evidence, dict) or not isinstance(recipe, dict):
            return None
        if scheduling and (not receipt.get("schema") or receipt.get("input_sha256") != input_sha
                           or not isinstance(native_status, str) or not native_status):
            return None
        if scheduling or require_strict_recipe:
            if recipe.get("mapper_policy") != policy or recipe.get("target_ends") != counts["targets"]:
                return None
        else:
            if "mapper_policy" in recipe and recipe.get("mapper_policy") != policy:
                return None
            if "target_ends" in recipe and recipe.get("target_ends") != counts["targets"]:
                return None
        # Do not predict native reuse from the worker's legacy compatibility
        # allowances: require current recipe, runtime and DEGAP source identity.
        if scheduling and not _current_native_recipe(tool, recipe):
            return None
        if tool == "degap":
            if not scheduling and not _degap_engine_matches(recipe):
                return None
            if recipe.get("degap_presets") != current_degap:
                return None
        mapping_path = job_dir / "mapping.json"
        if mapping_path.is_file():
            mapping = json.loads(mapping_path.read_bytes())
            if mapping.get("motif") != counts.get("motif") or mapping.get("targets") != counts["targets"]:
                return None
        proposal_path = Path(proposal_raw)
        if not proposal_path.is_file() or proposal_path.stat().st_size <= 0:
            return None
        if proposal_path != parent_path and not proposal_path.resolve(strict=True).is_relative_to(
            job_dir.resolve(strict=True)
        ):
            return None
        already_accepted = (job_dir.parents[1] / "04_accepted" / origin).exists()
        return origin, result, already_accepted

    def _find_reusable_native(tool):
        for prior in histories:
            old = (prior.get("tools") or {}).get(tool, {})
            if old.get("status") != "native_completed":
                continue
            origin = old.get("reused_from") or old.get("attempt")
            candidate = _validate_reusable_completion(
                tool,
                origin,
                require_input_sha=not bool(old.get("reused_from")),
                require_strict_recipe=(
                    prior.get("native_input_sha256") != input_sha or bool(old.get("reused_from"))
                ),
            )
            if candidate is not None:
                return candidate
        if published_state_compatible:
            old = (state.get("tools") or {}).get(tool, {})
            if old.get("status") == "published":
                origin = old.get("reused_from") or old.get("attempt")
                candidate = _validate_reusable_completion(
                    tool,
                    origin,
                    require_input_sha=False,
                    require_strict_recipe=True,
                )
                if candidate is not None:
                    return candidate
        for prior in published_histories:
            old = (prior.get("tools") or {}).get(tool, {})
            if old.get("status") not in ("published", "native_completed"):
                continue
            origin = old.get("reused_from") or old.get("attempt")
            candidate = _validate_reusable_completion(
                tool,
                origin,
                require_input_sha=not bool(old.get("reused_from")),
                require_strict_recipe=True,
            )
            if candidate is not None:
                return candidate
        return None

    return input_sha, job_path, _find_reusable_native, bool(histories)


class _CensusGenome:
    """Genome's terminal slices without staging two genome-sized scratch files."""

    def __init__(self, fasta):
        from lgz_step3 import END_SEARCH_WINDOW as width
        from telomere_path import BLOCK, INVALID

        self.records = {}
        record = None
        head = True
        with fasta.open("rb") as stream:
            while block := stream.read(BLOCK):
                # Finish a split header/line without an unbounded read. Work
                # in blocks, not one Python iteration per wrapped FASTA line.
                if not block.endswith(b"\n"):
                    block += stream.readline(BLOCK)
                if block.endswith(b"\r"):
                    block += stream.read(1)
                block = block.replace(b"\r\n", b"\n")
                for index, chunk in enumerate(block.split(b"\n>")):
                    if index or (head and chunk.startswith(b">")):
                        header, _, chunk = (chunk if index else chunk[1:]).partition(b"\n")
                        fields = header.split()
                        if len(header) + 2 >= BLOCK or not fields:
                            raise ValueError("invalid FASTA header")
                        name = fields[0].decode()
                        if name in self.records:
                            raise ValueError("duplicate FASTA chromosome")
                        record = self.records[name] = [b"", 0, b""]
                    seq = chunk.replace(b"\n", b"")
                    if record is None or INVALID.search(seq):
                        raise ValueError("invalid FASTA sequence")
                    left, length, right = record
                    record[0] = left + seq[:width - len(left)]
                    record[1] = length + len(seq)
                    record[2] = (right + seq[-width:])[-width:]
                head = block.endswith(b"\n")
        if not self.records or any(not n for _, n, _ in self.records.values()):
            raise ValueError("empty FASTA chromosome")

    def seq(self, name, start, end):
        left, length, right = self.records[name]
        if start == 0 and end == len(left):
            return left
        if end == length and start == length - len(right):
            return right
        raise ValueError("not a terminal census window")


def can_skip_native(layout, fasta, request):
    """Predict LGZ-only skips/reuse without publishing, syncing presets or creating jobs."""
    if request and request["baseline"] != "lgz":
        return False
    # publish_baseline copies q4 verbatim. On a first run 00_lgz doesn't
    # exist yet; on a rerun it might still refer to a different assembly.
    parent = _CensusGenome(fasta)
    rules, counts = census(layout, parent, parent)
    if counts["skip"] == "skipped_no_unresolved_ends":
        return not counts["targets"]
    if counts["skip"]:
        return not counts["motif"] and counts["skip"] in ("skipped_no_canonical_hits", "skipped_ambiguous_motif")
    if not request or not request["selected"] or not counts["motif"] or not counts["targets"]:
        return False
    state = current(layout) or {}
    if not state and not any(layout.path(f"{HOME}/batches").glob("*.json")):
        return False
    # Reuse (unlike a census skip) needs the actual committed, verified LGZ
    # lineage and seals, including the original read ordering and aliases.
    parent_dir, lineage, seal = resolve(layout, request, True)
    if layout.path("metadata/backbone_entry.json").is_file():
        from backbone_entry import origin
        lineage.update(origin(layout.root))
    inputs = _native_inputs(layout, request, lineage, seal, rules, counts)
    if state and _can_reuse_published_batch(layout, request, lineage, seal, counts, state, scheduling=True):
        return True
    _, _, find, _ = _native_lookup(layout, request, state, parent_dir / "assembly.fa", inputs, scheduling=True)
    return all(find(canonical_tool(tool)) is not None for tool in request["selected"])


def run(layout, lock, request, threads, *, integrated=True, max_parallel_tools=None):
    if type(threads) is not int or threads < 1:
        raise ValueError("telomere threads must be positive")
    layout_and_lock(layout.root, lock)
    recover(layout, lock)
    run_id = request["run_id"]
    rid = fingerprint(request)
    done = layout.path(f"{HOME}/completions/{run_id}.json")
    if telemetry:
        selected = {canonical_tool(t) for t in request["selected"]}
        for tool, unit in zip(("degap", "teloclip", "telocomp"), telemetry.TEL):
            if tool not in selected:
                telemetry.end(telemetry.begin(unit), "not_requested", "not_run")
    if not request["selected"]:
        durable_json(
            done,
            dict(
                schema="cgat.telomere-completion.v1", request_sha256=rid, status="not_requested", exit_code=0
            ),
        )
        return 0
    batch = uuid.uuid4().hex
    progress = layout.path(f"{HOME}/batches/{batch}.json")
    try:
        parent_dir, lineage, seal = resolve(layout, request, integrated, lock=lock)
    except (OSError, ValueError, KeyError) as e:
        if telemetry:
            for tool in selected:
                unit = "tel.telseeker" if tool == "degap" else "tel." + tool
                telemetry.end(telemetry.begin(unit, "blocked_parent", batch=batch), "skipped", "not_run")
        durable_json(progress, dict(status="blocked_parent", request_sha256=rid, error=str(e)))
        raise
    if any(canonical_tool(t) == "degap" for t in request["selected"]):
        sync_workspace(layout.root)
    state = current(layout) or {}
    published = dict(state.get("publications", {}))
    if layout.path("metadata/backbone_entry.json").is_file():
        from backbone_entry import origin
        lineage.update(origin(layout.root))
    base = lineage["parent_id"]
    variants = {}
    variant_meta = {}
    variant_assembly_shas = {}
    accepted_by_tool = {}
    tools = {}
    all_rows = []
    progress.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=progress.parent) as tmp, ExitStack() as stack:
        temp = Path(tmp)
        parent = stack.enter_context(Genome(parent_dir / "assembly.fa", temp))
        q3 = (
            parent
            if base == "lgz"
            else stack.enter_context(Genome(layout.path("05_final/00_lgz/assembly.fa"), temp))
        )
        census_phase = telemetry.begin("other", "tel_census", batch=batch) if telemetry else None
        try:
            rules, counts = census(layout, q3, parent)
        finally:
            if telemetry:
                telemetry.end(census_phase, "failed" if sys.exc_info()[0] else "success")
        inputs = _native_inputs(layout, request, lineage, seal, rules, counts)
        groups, aliases, read_manifests = inputs["groups"], inputs["aliases"], inputs["reads"]
        if state and _can_reuse_published_batch(layout, request, lineage, seal, counts, state):
            pointer = json.loads(layout.path(f"{HOME}/current.json").read_bytes())
            for stored_tool in request["selected"]:
                tool = canonical_tool(stored_tool)
                prior_row = state["tools"][tool]
                if telemetry:
                    unit = "tel.telseeker" if tool == "degap" else "tel." + tool
                    prior_attempt = prior_row.get("attempt")
                    phase = telemetry.begin(
                        unit, batch=state["batch"], tool_attempt=prior_attempt, parent_variant=base
                    )
                    telemetry.outcome(
                        phase,
                        dict(
                            status=prior_row["status"],
                            reused_from=prior_attempt if prior_row["status"] == "published" else None,
                            native_executed=False,
                        ),
                    )
            durable_json(
                done,
                dict(
                    schema="cgat.telomere-completion.v1",
                    request_sha256=rid,
                    batch=pointer["batch"],
                    sha256=pointer["sha256"],
                    reused_from_run_id=state["run_id"],
                    exit_code=0,
                ),
            )
            print(
                f"[TELOMERE CACHE_HIT] {base} batch={state['batch']} reused_from={state['run_id']}",
                flush=True,
            )
            return 0
        ordered = [canonical_tool(t) for t in request["selected"]]
        width = 1 if counts["skip"] else parallel_width(threads, len(ordered), max_parallel_tools)
        # Direct mapping pipelines require a mapper plus view, filter and sort.
        # Serialize below that minimum; supervised lanes also enforce affinity
        # across conversion helpers and nested library threads.
        supervised = not counts["skip"] and (width > 1 or "CGAT_RESOURCE_BROKER" in os.environ
                                               or "CGAT_REFINE_ATTEMPT_TIMEOUT" in os.environ)
        if any(t in ordered for t in ("teloclip", "telocomp")):
            width = min(width, max(1, threads // 4))
        outcomes, intervals = {}, {}
        input_sha, job_path, _find_reusable_native, interrupted = _native_lookup(
            layout, request, state, parent.path, inputs, threads=threads, width=width
        )
        supervised |= interrupted

        def final_metrics(exc_type, exc, tb):
            if telemetry:
                failed = exc_type is not None
                for tool, (phase, at) in intervals.items():
                    record = dict(tools.get(tool, {}))
                    if failed:
                        record["status"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
                    telemetry.outcome(phase, record, at_ns=at)
        stack.push(final_metrics)

        def start(tool, attempt):
            tools[tool] = dict(status="running", request_attempt=attempt, attempt=attempt, native_executed=False)
            durable_json(progress, dict(batch=batch, status="running", request_sha256=rid, parent=lineage, tools=tools,
                                        native_inputs=inputs, native_input_sha256=input_sha))

        def record_failure(record, error):
            attempt = record["attempt"]
            kind = type(error).__name__
            message = str(error).strip() or kind
            durable_json(layout.path(f"{HOME}/errors/{attempt}.json"), dict(type=kind, message=message))
            # Supervised workers wrap the exception in ToolError. Only publish
            # fixed labels, never arbitrary commands, input paths or read IDs.
            probe = re.match(r"(?:AlignmentCacheError: )?failed to probe verified (samtools|minimap2) version:", message)
            summary = "telomere task failed"
            if probe:
                reason = "timed out" if "timed out" in message else "failed"
                summary = f"{probe[1]} version probe {reason}"
            record.update(error_type=kind, error=f"{kind}: {summary} (attempt {attempt})")

        def _has_reusable_native(tool):
            try:
                return _find_reusable_native(tool) is not None
            except (OSError, ValueError, KeyError, TypeError):
                return False

        share_alignment_pair = not counts["skip"] and {"teloclip", "telocomp"}.issubset(ordered)
        prewarmed_cache_threads = None

        def prepare(tool, attempt):
            start(tool, attempt)
            reusable = _find_reusable_native(tool)
            if reusable is not None:
                origin, result, already_accepted = reusable
                if already_accepted:
                    tools[tool].update(reused_from=origin)
                else:
                    tools[tool].update(attempt=origin, reused_from=origin)
                return None, result
            job = job_path(tool, attempt)
            job.mkdir(parents=True, exist_ok=False)
            task = dict(
                root=str(layout.root),
                groups=groups,
                counts=counts,
                helpers=3 if tool != "degap" else 0,
                parent=str(parent.path),
                job=str(job),
                lineage=lineage,
                share_alignments=tool != "degap" and share_alignment_pair,
            )
            if tool != "degap" and prewarmed_cache_threads is not None:
                task["alignment_cache_threads"] = prewarmed_cache_threads
            return task, None

        def finish(tool, result, error, reused):
            record = tools[tool]
            origin = record.get("reused_from") or record["attempt"]
            job = job_path(tool, origin)
            record["native_executed"] = not reused and (job/"native-started").is_file()
            if error:
                # Persist before waiting for other tools (potentially hours).
                record_failure(record, error)
            elif not reused:
                proposal = Path(result[0])
                if proposal != parent.path and not proposal.resolve(strict=True).is_relative_to(job):
                    raise ValueError("proposal outside native attempt")
                if tool == "degap" and isinstance(result[3], dict):
                    result[3].setdefault("degap_engine", _current_degap_engine_identity())
                path = job/"native-completion.json"
                durable_json(path, dict(schema="cgat.tel-native-completion.v1", origin=origin, tool=tool,
                                        input_sha256=input_sha, result=result))
            record["status"] = "failed" if error else "native_completed"
            outcomes[tool] = result, error
            durable_json(progress, dict(batch=batch, status="running", tools=tools, native_inputs=inputs,
                                        native_input_sha256=input_sha, request_sha256=rid))

        def verify():
            try:
                check_aliases(aliases)
                check_seal(seal)
            except (OSError, ValueError):
                durable_json(progress, dict(batch=batch, status="invalidated", request_sha256=rid))
                raise

        if not counts["skip"] and "degap" in ordered and any(t in ordered for t in ("teloclip", "telocomp")):
            try:
                from refinement_read_subtraction import prepare_read_subtraction_for_conversions
                from refinement_reads import shared_cache
                from refinement_recipes import prepare_native_reads

                degap_params = effective_degap(layout.root)
                sub_mode = degap_params.get("read_subtraction", "auto")
                if sub_mode in ("shadow", "auto"):
                    pre_reads = prepare_native_reads(
                        "degap", groups, shared_cache(layout), shared_degap=True, include_degap_parts=False
                    )
                    if pre_reads.get("conversions"):
                        prepare_read_subtraction_for_conversions(
                            pre_reads["conversions"],
                            Path(parent.path),
                            mode=sub_mode,
                            threads=threads,
                            policy=project_policy(layout.root),
                            motif=counts.get("motif"),
                            allow_step3_reuse=True,
                            target_count=len(counts.get("targets") or ()),
                            baseline_bp=sum(n for _, n, _ in parent.records.values()) or None,
                        )
            except Exception as exc:
                print(f"[TELOMERE] ReadSubtraction prewarm skipped ({exc}); tools will proceed normally.", flush=True)

        all_consumers_reusable = share_alignment_pair and all(
            _has_reusable_native(consumer) for consumer in ("teloclip", "telocomp")
        )
        if (
            share_alignment_pair
            and not all_consumers_reusable
            and "CGAT_RESOURCE_BROKER" not in os.environ
            and "alignment_cache" in inspect.signature(execute).parameters
        ):
            try:
                with bounded_affinity(threads):
                    prewarm_info = prewarm_alignment_cache(
                        layout,
                        parent,
                        counts,
                        groups,
                        threads,
                        parent_lineage=lineage,
                        work_dir=temp,
                    )
                if prewarm_info.get("warmed") and prewarm_info.get("threads"):
                    prewarmed_cache_threads = prewarm_info["threads"]
                    pools = ",".join(
                        f"{kind}:{info.get('pool', 'unknown')}" for kind, info in sorted(prewarm_info["platforms"].items())
                    )
                    print(
                        f"[TELOMERE] Shared alignment cache prewarmed "
                        f"(threads={prewarmed_cache_threads}, platforms={pools}).",
                        flush=True,
                    )
            except Exception as exc:
                prewarmed_cache_threads = None
                print(
                    f"[TELOMERE] Shared alignment cache prewarm skipped ({exc}); tools will proceed normally.",
                    flush=True,
                )

        two_phase_degap = (
            share_alignment_pair
            and "degap" in ordered
            and (prewarmed_cache_threads is not None or all_consumers_reusable)
        )

        if supervised:
            try:
                if two_phase_degap:
                    cached_tools = [t for t in ordered if t in ("teloclip", "telocomp")]
                    remaining_tools = [t for t in ordered if t not in ("teloclip", "telocomp")]
                    if cached_tools:
                        supervise(
                            temp,
                            cached_tools,
                            threads,
                            min(width, len(cached_tools)),
                            prepare,
                            finish,
                            verify,
                            family="tel",
                            batch=batch,
                            parent_variant=base,
                            intervals=intervals,
                        )
                    if remaining_tools:
                        supervise(
                            temp,
                            remaining_tools,
                            threads,
                            min(width, len(remaining_tools)),
                            prepare,
                            finish,
                            verify,
                            family="tel",
                            batch=batch,
                            parent_variant=base,
                            intervals=intervals,
                        )
                else:
                    supervise(temp, ordered, threads, width, prepare, finish, verify,
                              family="tel", batch=batch, parent_variant=base, intervals=intervals)
            except KeyboardInterrupt:
                for tool, record in tools.items():
                    if tool not in outcomes:
                        record["status"] = "interrupted"
                        record["native_executed"] = (
                            not bool(record.get("reused_from"))
                            and (job_path(tool, record["attempt"]) / "native-started").is_file()
                        )
                    else:
                        _, error = outcomes[tool]
                        record["status"] = "failed" if error else "native_completed"
                durable_json(progress, dict(batch=batch, status="interrupted", request_sha256=rid, tools=tools, native_inputs=inputs, native_input_sha256=input_sha))
                raise
        for tool in ordered:
            key = f"tel-{base}-{tool}"
            if not supervised:
                start(tool, uuid.uuid4().hex)
            record = tools[tool]
            attempt = record["attempt"]
            decisions = {}
            job = None
            verify()
            unit = "tel.telseeker" if tool == "degap" else "tel." + tool
            phase = telemetry.begin(unit, batch=batch, tool_attempt=attempt, parent_variant=base) if telemetry and not supervised else None
            try:
                if counts["skip"]:
                    record.update(status=counts["skip"])
                    native_status = counts["skip"]
                else:
                    job_origin = record.get("reused_from") or attempt
                    job = job_path(tool, job_origin)
                    if not supervised:
                        reusable = _find_reusable_native(tool)
                        if reusable is not None:
                            origin, result, already_accepted = reusable
                            if already_accepted:
                                record.update(reused_from=origin)
                            else:
                                record.update(attempt=origin, reused_from=origin)
                                attempt = origin
                            job = job_path(tool, origin)
                            proposal, native_status, raw_evidence, recipe = result
                            proposal = Path(proposal)
                            evidence = {
                                k: (
                                    {**v, "extension": v["extension"].encode("ascii")}
                                    if isinstance(v.get("extension"), str)
                                    else dict(v)
                                )
                                for k, v in raw_evidence.items()
                            }
                        else:
                            job.mkdir(parents=True, exist_ok=False)
                            with bounded_affinity(threads):
                                proposal, native_status, evidence, recipe = execute_consumer(
                                    tool,
                                    layout,
                                    job,
                                    parent,
                                    counts,
                                    groups,
                                    threads,
                                    tool != "degap" and share_alignment_pair,
                                    lineage,
                                    alignment_cache_threads=prewarmed_cache_threads if tool != "degap" else None,
                                )
                            if proposal != parent.path and not proposal.resolve(strict=True).is_relative_to(job):
                                raise ValueError("proposal outside native attempt")
                            if tool == "degap" and isinstance(recipe, dict):
                                recipe.setdefault("degap_engine", _current_degap_engine_identity())
                            serialized_evidence = {
                                k: (
                                    {**v, "extension": v["extension"].decode("ascii")}
                                    if isinstance(v.get("extension"), bytes)
                                    else dict(v)
                                )
                                for k, v in evidence.items()
                            }
                            durable_json(
                                job / "native-completion.json",
                                dict(
                                    schema="cgat.tel-native-completion.v1",
                                    origin=attempt,
                                    tool=tool,
                                    input_sha256=input_sha,
                                    result=[str(proposal), native_status, serialized_evidence, recipe],
                                ),
                            )
                    else:
                        result, error = outcomes.pop(tool)
                        if error:
                            raise error
                        proposal, native_status, raw_evidence, recipe = result
                        proposal = Path(proposal)
                        evidence = {
                            k: (
                                {**v, "extension": v["extension"].encode("ascii")}
                                if isinstance(v.get("extension"), str)
                                else dict(v)
                            )
                            for k, v in raw_evidence.items()
                        }
                    record.update(native_executed=not bool(record.get("reused_from")), native_status=native_status)
                    _backfill_anchor_alignment_metrics(tool, job, evidence)
                    if proposal == parent.path:
                        decisions, accepted = admit(parent, parent, evidence, counts["targets"], rules)
                    else:
                        with Genome(proposal, temp) as candidate:
                            decisions, accepted = admit(parent, candidate, evidence, counts["targets"], rules)
                    final = temp / key
                    patch = layout.path(
                        f"04_refinement/automatic/telomere/{base}/{tool}/04_accepted/{attempt}/patches.fa"
                    )
                    rows = end_rows(batch, lineage, tool, counts, native_status, decisions)
                    known_sha = {}
                    desc = materialize(
                        final,
                        patch,
                        parent,
                        lineage,
                        key,
                        accepted,
                        decisions,
                        rules,
                        rows,
                        recipe,
                        attempt,
                        assembly_sha_out=known_sha,
                    )
                    if "assembly.fa" in known_sha:
                        variant_assembly_shas[key] = known_sha["assembly.fa"]
                    invocation_dir = job_path(tool, attempt)
                    invocation_dir.mkdir(parents=True, exist_ok=True)
                    invocation_payload = dict(
                        status="staged",
                        attempt=attempt,
                        parent=lineage,
                        request_sha256=rid,
                        recipe=recipe,
                        provenance_sha256=sha256_file(final / "provenance.json"),
                    )
                    if record.get("reused_from"):
                        invocation_payload["reused_from"] = record["reused_from"]
                    durable_json(invocation_dir / "invocation.json", invocation_payload)
                    variants[key] = (final, patch)
                    accepted_by_tool[tool] = dict(accepted)
                    variant_meta[key] = (tool, attempt, decisions, desc, recipe, native_status, patch)
                    record.update(status="published", accepted=len(accepted))
            except Exception as e:
                if "error" not in record:
                    record_failure(record, e)
                record.update(
                    status="failed",
                    native_executed=bool(
                        not record.get("reused_from") and job and (job / "native-started").is_file()
                    ),
                )
                native_status = "failed"
                decisions = {}
            finally:
                if telemetry and not supervised:
                    telemetry.outcome(phase, record)
            rows = end_rows(batch, lineage, tool, counts, native_status, decisions)
            if native_status == "failed" and record.get("error"):
                for row in rows:
                    if row["target"]:
                        row["reason"] = record["error"]
            all_rows.extend(rows)
        code = int(any(r["status"] == "failed" for r in tools.values()))
        # Resolve against staged strict variants, never against a public parent.
        # The same journal commits their ledgers, direct links and catalog.
        resolutions, public = {}, {}
        if variants:
            fallback_inputs = {}
            for key, (final, _) in variants.items():
                files = {"assembly.fa": variant_assembly_shas[key],
                         "final_path.json": sha256_file(final / "final_path.json")}
                fallback_inputs[key] = (final / "assembly.fa", dict(
                    transaction=batch, parent=lineage, inventory=dict(files=files)))
            resolutions, public = final_fallback.stage(layout, batch, fallback_inputs, temp, tel_parent=parent_dir)
            for key, projection in public.items():
                tool = key.rsplit("-", 1)[1]
                tools[tool]["public_fallbacks"] = projection["edits"]
        report = temp / "report"
        native_dirs = {}
        for stored_tool in request["selected"]:
            c_tool = canonical_tool(stored_tool)
            degap_record = tools.get("degap") or {}
            degap_origin = degap_record.get("reused_from") or degap_record.get("attempt")
            if c_tool == "degap" and degap_origin:
                cand_native = layout.path(
                    f"04_refinement/automatic/telomere/{base}/degap/02_jobs/{degap_origin}/native"
                )
                if cand_native.is_dir():
                    native_dirs["degap"] = cand_native
        private_reads_list = [f for grp in request["groups"].values() for f in grp]
        with telemetry.phase("other", "tel_report", batch=batch) if telemetry else nullcontext():
            comparison_payload = write(
                report,
                batch,
                lineage,
                counts,
                tools,
                all_rows,
                native_dirs=native_dirs,
                private_paths=private_reads_list,
            )
        if "backbone_entry" in lineage:
            from backbone_comparison import measure
            from backbone_entry import entry
            durable_json(report / "backbone_entry.json", entry(layout.root))
            for key,(directory,_) in variants.items():
                measure(layout.root, directory/"assembly.fa", key, output=report/(key+".comparison.json"), threads=threads)
        coupled_matrix = compute_coupled_end_matrix(parent, accepted_by_tool, counts["before"], rules)
        anchor_cert = certify_parent_anchors(parent_dir, parent, lineage, coupled_end_matrix=coupled_matrix)
        # Native work is independent; results.tsv and the overview are not.
        # Read historical parent statuses only once gap publication is stable.
        if getattr(lock, "refinement_fd", None) is not None:
            if os.read(lock.refinement_fd, 1) != b"P":
                raise ValueError("invalid refinement publication barrier")
        catalog = {r[0]: r for r in catalog_rows(layout)}
        for tool, record in tools.items():
            key = f"tel-{base}-{tool}"
            old = catalog.get(key, [key, "", "", "", "", "", "", ""])
            catalog[key] = [key, record["attempt"], record["status"], *old[3:]]
        verify()
        tx = Transaction(layout, lock, batch)
        report_rel = "06_report/04_telomere/" + batch
        tx.add(report_rel, report)
        immutable_variants = {}
        for key, (final, patch) in variants.items():
            rel = "05_final/details/telomere/" + key
            name = layout.result_prefix + "." + key + ".fa"
            prior = published.get(key)
            expected = prior["inventory"] if prior else None
            direct = temp / name
            projection = public.get(key)
            if projection:
                family = Path(projection["fasta"]).parts[1]
                os.link(temp / family / (key + ".provisional.fa"), direct)
            else:
                os.link(final / "assembly.fa", direct)
            known_sha = variant_assembly_shas.get(key)
            tx.add(
                rel,
                final,
                expected,
                known_hashes=({"assembly.fa": known_sha} if known_sha else None),
            )
            inv = tx.entries[-1]["next"]
            sha = inv["files"]["assembly.fa"]
            if resolutions and any(inv["files"][k] != v for k, v in fallback_inputs[key][1]["inventory"]["files"].items()):
                raise ValueError("telomere fallback strict input changed")
            public_sha = projection["sha256"] if projection else sha
            _inspect_entry(layout, name, public_sha, direct)
            tx.add(
                "05_final/" + name,
                direct,
                catalog[key][6] if expected else None,
                known_hashes=public_sha,
            )
            tool_name, attempt_id, decisions_map, desc_map, recipe_map, n_status, patch_file = variant_meta[key]
            patch_sha = sha256_file(patch_file) if desc_map else None
            portable = build_portable_tel_artifacts(
                key=key,
                tool=tool_name,
                batch=batch,
                attempt=attempt_id,
                lineage=lineage,
                parent_genome=parent,
                decisions=decisions_map,
                additions_desc=desc_map,
                rules=rules,
                recipe=recipe_map,
                native_status=n_status,
                server_provenance_sha256=inv["files"]["provenance.json"],
                output_fasta_sha256=sha,
                patch_fasta_sha256=patch_sha,
                anchor_certificate=anchor_cert,
            )
            imm_stage = temp / ("imm-" + key)
            imm_stage.mkdir()
            (imm_stage / "portable_version.json").write_bytes(canonical_utf8_json(portable["version_object"]))
            (imm_stage / "candidate_rows.json").write_bytes(canonical_utf8_json(portable["candidate_rows"]))
            if portable["anchor_certificate"] is not None:
                (imm_stage / "anchor_certificate.json").write_bytes(
                    canonical_utf8_json(portable["anchor_certificate"])
                )
            staged_final = tx.home / f"new-{len(tx.entries) - 2}"
            for fname in ("provenance.json", "final_path.json", "sources.tsv", "ends.tsv"):
                os.link(staged_final / fname, imm_stage / fname)
            if patch_sha is not None:
                os.link(patch_file, imm_stage / "patches.fa")
            imm_rel = f"{HOME}/publications/{batch}/{key}"
            tx.add(imm_rel, imm_stage)
            imm_inv = tx.entries[-1]["next"]
            immutable_variants[key] = dict(
                tool=tool_name,
                attempt=attempt_id,
                dir=imm_rel,
                inventory=imm_inv,
                patch_rel=(imm_rel + "/patches.fa") if patch_sha is not None else None,
                patch_sha256=patch_sha,
                has_anchor_certificate=portable["anchor_certificate"] is not None,
                output_fasta_sha256=sha,
            )
            owner = f"{OWNERS}/{name}.json"
            staged = temp / (key + ".owner")
            owner_state = {"next": public_sha}
            if projection:
                owner_state["fallback"] = dict(projection, publication=batch)
            durable_json(staged, owner_state)
            tx.add(owner, staged, identity(layout.path(owner)))
            pub = dict(
                transaction=batch,
                attempt=attempt_id,
                tool=tool_name,
                inventory=inv,
                parent=lineage,
                immutable_dir=imm_rel,
                immutable_inventory=imm_inv,
                patch_sha256=patch_sha,
                has_anchor_certificate=portable["anchor_certificate"] is not None,
            )
            if projection:
                pub.update(strict_stat=file_stat_stamp(staged_final / "assembly.fa"), public_stat=projection["fasta_stat"])
            private = f"{HOME}/publication/{key}.json"
            previous = layout.path(private)
            if prior and json.loads(previous.read_bytes()) != prior:
                raise ValueError("changed prior telomere publication")
            staged = temp / (key + ".pub")
            durable_json(staged, pub)
            tx.add(private, staged, identity(previous) if prior else None)
            published[key] = pub
            n = tools[key.rsplit("-", 1)[1]]["accepted"]
            status = "extended" if n else "unchanged_from_parent"
            if projection:
                n += len(projection["edits"])
                status = "accepted_fallback"
            catalog[key][3:] = [status, str(n), name, public_sha, batch]
        fallback_ledgers = {}
        for family, resolution in resolutions.items():
            directory = temp / family
            fallback_ledgers[family] = sha256_file(directory / "resolution.json")
            if family == final_fallback.TEL:
                pointer = temp / "fallback-pointer"
                durable_json(pointer, dict(batch_id=batch, sha256=fallback_ledgers[family]))
                rel = telomere_fallback.CURRENT
                tx.add(rel, pointer, identity(layout.path(rel)))
            known = {key + ".provisional.fa": v["sha256"] for key, v in resolution["versions"].items() if "sha256" in v}
            tx.add(f"05_final/{family}/{batch}", directory, known_hashes=known)
        auto, manual = _read_catalog(layout)
        if manual != _manual_rows(layout) or [r for r in auto if valid_key(r[0])] != catalog_rows(layout):
            raise ValueError("catalog projection changed")
        data = _encode(
            [r for r in auto if not valid_key(r[0])] + [catalog[k] for k in sorted(catalog)] + manual
        )
        catsha = hashlib.sha256(data).hexdigest()
        _inspect_entry(layout, "results.tsv", catsha, None)
        staged = temp / "catalog"
        staged.write_bytes(data)
        tx.add("05_final/results.tsv", staged, identity(layout.path("05_final/results.tsv")))
        owner = OWNERS + "/results.tsv.json"
        staged = temp / "owner"
        durable_json(staged, {"next": catsha})
        tx.add(owner, staged, identity(layout.path(owner)))
        overview = layout.path("06_report/report.html")
        from report_overview_data import current_completion

        if not current_completion(layout):
            raise ValueError("cannot attach telomere report to unowned overview")
        staged = temp / "overview"
        from telomere_report import TAG, extract_batch

        html = overview.read_text(encoding="utf-8")
        if state:
            if extract_batch(html) != state["batch"]:
                raise ValueError("unowned/modified prior telomere overview block")
        elif TAG in html:
            raise ValueError("unowned/modified prior telomere overview block")
        staged.write_text(overlay(html, batch, comparison_payload), encoding="utf-8")
        if automatic_overview_digest(staged) != automatic_overview_digest(overview):
            raise ValueError("telomere block changed gap overview")
        tx.add("06_report/report.html", staged, identity(overview))
        proof = dict(
            schema="cgat.telomere-batch.v2", read_aliases=aliases,
            read_manifest=read_manifests.get("degap", []),
            batch=batch,
            request_sha256=rid,
            run_id=run_id,
            parent=lineage,
            seal=seal,
            report=report_rel,
            target_ends=counts["targets"],
            report_files=tx.entries[0]["next"],
            collection=None,
            archive_sha256=None,
            anchor_certified=anchor_cert is not None,
            immutable_variants=immutable_variants,
            fallback_seals={k: v["sidecar_sha256"] for k, v in resolutions.items()} or None,
            fallback_ledgers=fallback_ledgers,
            catalog=catalog,
            publications=published,
            tools=tools,
            exit_code=code,
        )
        staged = temp / "proof"
        durable_json(staged, proof)
        proof_sha = sha256_file(staged)
        tx.add(f"{HOME}/batch-publication/{batch}.json", staged)
        pointer = dict(batch=batch, sha256=proof_sha)
        cur = HOME + "/current.json"
        staged = temp / "current"
        durable_json(staged, pointer)
        tx.add(cur, staged, identity(layout.path(cur)))
        durable_json(
            temp / "done",
            dict(schema="cgat.telomere-completion.v1", request_sha256=rid, **pointer, exit_code=code),
        )
        tx.add(done.relative_to(layout.root).as_posix(), temp / "done")
        tx.commit()
        durable_json(
            progress,
            dict(
                batch=batch,
                status="partial_failure"
                if code and variants
                else "failed"
                if code
                else counts["skip"] or "published",
                parent=lineage,
                tools=tools,
                native_inputs=inputs,
                native_input_sha256=input_sha,
                request_sha256=rid,
            ),
        )
        # Standalone Tel updates the unified project delivery under the existing lock
        # (never acquiring a second WorkspaceLock). Integrated runs publish at final delivery.
        if not integrated and layout.project_delivery and anchor_cert is not None:
            baseline_receipt = layout.path(".runtime/refinement/lgz_baseline.json")
            report_dir = layout.path("report")
            if (
                baseline_receipt.is_file()
                and (report_dir / "manifest.json").is_file()
                and (report_dir / "report.html").is_file()
                and (report_dir / "render_report.py").is_file()
            ):
                from project_delivery_publish import publish_current

                phase = telemetry.begin("delivery", batch=batch) if telemetry else None
                try:
                    artifacts = publish_current(layout.root, lock)
                    if telemetry:
                        telemetry.publication(artifacts)
                finally:
                    if telemetry:
                        telemetry.end(phase, "failed" if sys.exc_info()[0] else "success")
        print("[TELOMERE]", base, report_rel, flush=True)
        return code
