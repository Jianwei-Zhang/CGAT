"""Run independent engines, then atomically expose a common-parent generation."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import sys
import uuid
from contextlib import ExitStack, nullcontext
from job_final_catalog import _read_catalog, _manual_rows, _encode, _inspect_entry, OWNERS
from refine_report import automatic_overview_digest
from refinement_batch import check_seal, parallel_width, supervise
from workspace_layout import WorkspaceLayout
from refinement_commit import layout_and_lock, inventory
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from workspace_migration import durable_json
from telomere_anchor import (
    build_portable_tel_artifacts,
    certify_parent_anchors,
    compute_coupled_end_matrix,
)
from telomere_config import HOME, canonical_tool
from telomere_baseline import resolve, census, scan
from telomere_admission import admit
from telomere_catalog import current, valid_key, catalog_rows
from telomere_commit import Transaction, identity, recover
from telomere_path import Genome, write_assembly
from telomere_recipes import execute
from project_minimap import project_policy
from telomere_report import end_rows, table, write, overlay, extract_batch
from telomere_tools import resolve as resolve_tool_runtime, _normalize_telomere_receipt
from refinement_policy import canonical_utf8_json


def materialize(directory, patch, parent, lineage, key, accepted, decisions, rules, rows, recipe, attempt):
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
    write_assembly(parent, accepted, directory / "assembly.fa")
    with Genome(directory / "assembly.fa", directory) as result:
        signals = scan(result, rules)
        for c, (_, n, header) in parent.records.items():
            l = len(accepted.get(c + ".L", b""))
            r = len(accepted.get(c + ".R", b""))
            m = result.records[c][1]
            if result.records[c][2] != header or m != n + l + r:
                raise ValueError("invalid delivered header or extent")
            for a in range(0, n, 1 << 20):
                b = min(n, a + (1 << 20))
                if parent.seq(c, a, b) != result.seq(c, l + a, l + b):
                    raise ValueError("delivered body changed")
            for s in "LR":
                if signals[c + "." + s]["present"] != decisions[c + "." + s]["after"]["present"]:
                    raise ValueError("delivered terminal signal differs from admission")
                decisions[c + "." + s]["after"] = signals[c + "." + s]
    durable_json(
        directory / "provenance.json",
        dict(
            schema="cgat.telomere-provenance.v1",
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
        options = {}
        if task.get("share_alignments"):
            try:
                from telomere_alignment_cache import TelomereAlignmentCache
            except ImportError:
                pass  # direct producer on runtimes without the alignment cache
            else:
                options.update(alignment_cache=TelomereAlignmentCache(root / ".runtime/telomere/alignment_cache"),
                               parent_lineage=task["lineage"])
        path, status, evidence, recipe = execute(tool, WorkspaceLayout.detect(root), Path(task["job"]),
                                                genome, task["counts"], task["groups"], threads, **options)
        for row in evidence.values():
            if "extension" in row:
                row["extension"] = row["extension"].decode("ascii")
        return [str(path), status, evidence, recipe]


def _matching_tool_runtime(tool, saved_sha):
    if not isinstance(saved_sha, str) or not saved_sha:
        return False
    actual = resolve_tool_runtime(tool)
    allowed = {fingerprint(actual), fingerprint(_normalize_telomere_receipt(actual))}
    receipt = Path(sys.prefix).resolve() / f"conda-meta/cgat-telomere-{tool}.json"
    if receipt.is_file() and not receipt.is_symlink():
        old = json.loads(receipt.read_bytes())
        if _normalize_telomere_receipt(old) == _normalize_telomere_receipt(actual):
            allowed.add(fingerprint(old))
    return saved_sha in allowed


def _producer_receipts_match(layout, recipe):
    if "shared_alignment_producers" not in recipe:
        return True  # original v2 publication (direct SAM pipeline)
    try:
        from telomere_alignment_cache import validate_producer_receipt
    except ImportError:
        return False
    producers = recipe["shared_alignment_producers"]
    if not isinstance(producers, dict) or not producers:
        return False
    for platform, row in producers.items():
        receipt = validate_producer_receipt(layout.path(row["producer_receipt_relpath"]),
                                            row["producer_receipt_sha256"])
        if (receipt["artifact"]["uncompressed_sha256"] != row["uncompressed_sha256"]
                or receipt["binding"]["platform"] != platform):
            return False
    return True


def _can_reuse_published_batch(layout, request, lineage, seal, counts, state):
    """Return True iff the current published telomere batch cryptographically matches this request."""
    try:
        if not state or state.get("schema") != "cgat.telomere-batch.v2" or state.get("exit_code") != 0:
            return False
        if state.get("parent") != lineage:
            return False
        selected = [canonical_tool(t) for t in request["selected"]]
        prior_tools = state.get("tools")
        if not isinstance(prior_tools, dict) or set(prior_tools) != set(selected):
            return False
        expected_status = counts["skip"] or "published"
        if any((prior_tools.get(t) or {}).get("status") != expected_status for t in selected):
            return False
        prior_seal = state.get("seal")
        if not isinstance(prior_seal, dict) or prior_seal != seal:
            return False
        check_seal(prior_seal)
        if inventory(layout.path(state["report"])) != state.get("report_files"):
            return False
        base = lineage["parent_id"]
        published_tools = [t for t in selected if expected_status == "published"]
        imm_map = state.get("immutable_variants")
        expected_keys = {f"tel-{base}-{t}" for t in published_tools}
        if not isinstance(imm_map, dict) or set(imm_map) != expected_keys:
            return False
        policy = project_policy(layout.root) if published_tools else None
        for tool in published_tools:
            key = f"tel-{base}-{tool}"
            imm = imm_map[key]
            if inventory(layout.path(imm["dir"])) != imm["inventory"]:
                return False
            if imm.get("patch_sha256") is not None:
                if not imm.get("patch_rel") or sha256_file(layout.path(imm["patch_rel"])) != imm["patch_sha256"]:
                    return False
            details_dir = layout.path("05_final/details/telomere/" + key)
            if inventory(details_dir) != state["publications"][key]["inventory"]:
                return False
            prov = json.loads((details_dir / "provenance.json").read_bytes())
            recipe = prov.get("recipe") or {}
            if not _producer_receipts_match(layout, recipe):
                return False
            if (
                prov.get("attempt") != prior_tools[tool].get("attempt")
                or prov.get("parent") != lineage
                or recipe.get("mapper_policy") != policy
                or recipe.get("target_ends") != counts["targets"]
                or not _matching_tool_runtime(tool, recipe.get("runtime_sha256"))
            ):
                return False
        auto, _ = _read_catalog(layout)
        if [r for r in auto if valid_key(r[0])] != catalog_rows(layout):
            return False
        html = layout.path("06_report/report.html").read_text(encoding="utf-8")
        if extract_batch(html) != state["batch"]:
            return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def run(layout, lock, request, threads, *, integrated=True, max_parallel_tools=None):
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
    state = current(layout) or {}
    catalog = {r[0]: r for r in catalog_rows(layout)}
    published = dict(state.get("publications", {}))
    if layout.path("metadata/backbone_entry.json").is_file():
        from backbone_entry import origin
        lineage.update(origin(layout.root))
    base = lineage["parent_id"]
    variants = {}
    variant_meta = {}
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
        if not counts["skip"]:
            for group in request["groups"].values():
                for f in group:
                    seal[f] = sha256_file(Path(f))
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
        outcomes = {}

        def start(tool, attempt):
            tools[tool] = dict(status="running", attempt=attempt, native_executed=False)
            durable_json(progress, dict(batch=batch, status="running", request_sha256=rid, parent=lineage, tools=tools))

        def job_path(tool, attempt):
            return layout.path(f"04_refinement/automatic/telomere/{base}/{tool}/02_jobs/{attempt}")

        def prepare(tool, attempt):
            start(tool, attempt)
            job = job_path(tool, attempt)
            job.mkdir(parents=True, exist_ok=False)
            return dict(root=str(layout.root), groups=request["groups"], counts=counts,
                        parent=str(parent.path), job=str(job), lineage=lineage,
                        share_alignments=tool != "degap" and {"teloclip", "telocomp"}.issubset(ordered)), None

        def finish(tool, result, error, reused):
            outcomes[tool] = result, error

        def verify():
            try:
                check_seal(seal)
            except (OSError, ValueError):
                durable_json(progress, dict(batch=batch, status="invalidated", request_sha256=rid))
                raise

        if width > 1:
            try:
                supervise(temp, ordered, threads, width, prepare, finish, verify,
                          family="tel", batch=batch, parent_variant=base)
            except KeyboardInterrupt:
                for tool, record in tools.items():
                    if tool not in outcomes:
                        record["status"] = "interrupted"
                    else:
                        _, error = outcomes[tool]
                        record["status"] = "failed" if error else "native_completed"
                durable_json(progress, dict(batch=batch, status="interrupted", request_sha256=rid, tools=tools))
                raise
        for tool in ordered:
            key = f"tel-{base}-{tool}"
            if width == 1:
                start(tool, uuid.uuid4().hex)
            record = tools[tool]
            attempt = record["attempt"]
            decisions = {}
            job = None
            verify()
            unit = "tel.telseeker" if tool == "degap" else "tel." + tool
            phase = telemetry.begin(unit, batch=batch, tool_attempt=attempt, parent_variant=base) if telemetry and width == 1 else None
            try:
                if counts["skip"]:
                    record.update(status=counts["skip"])
                    native_status = counts["skip"]
                else:
                    job = job_path(tool, attempt)
                    if width == 1:
                        job.mkdir(parents=True, exist_ok=False)
                        proposal, native_status, evidence, recipe = execute(
                            tool, layout, job, parent, counts, request["groups"], threads
                        )
                    else:
                        result, error = outcomes.pop(tool)
                        if error:
                            raise error
                        proposal, native_status, evidence, recipe = result
                        proposal = Path(proposal)
                        for row in evidence.values():
                            if "extension" in row:
                                row["extension"] = row["extension"].encode("ascii")
                    record.update(native_executed=True, native_status=native_status)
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
                    desc = materialize(
                        final, patch, parent, lineage, key, accepted, decisions, rules, rows, recipe, attempt
                    )
                    durable_json(
                        job / "invocation.json",
                        dict(
                            status="staged",
                            attempt=attempt,
                            parent=lineage,
                            request_sha256=rid,
                            recipe=recipe,
                            provenance_sha256=sha256_file(final / "provenance.json"),
                        ),
                    )
                    variants[key] = (final, patch)
                    accepted_by_tool[tool] = dict(accepted)
                    variant_meta[key] = (tool, attempt, decisions, desc, recipe, native_status, patch)
                    record.update(status="published", accepted=len(accepted))
            except Exception as e:
                # No raw path, molecule ID or native command in the portable failure reason.
                durable_json(
                    layout.path(f"{HOME}/errors/{attempt}.json"), dict(type=type(e).__name__, message=str(e))
                )
                record.update(
                    status="failed",
                    native_executed=bool(job and (job / "native-started").is_file()),
                    error_type=type(e).__name__,
                )
                native_status = "failed"
                decisions = {}
            finally:
                if telemetry and width == 1:
                    telemetry.outcome(phase, record)
            all_rows.extend(end_rows(batch, lineage, tool, counts, native_status, decisions))
            old = catalog.get(key, [key, "", "", "", "", "", "", ""])
            catalog[key] = [key, attempt, record["status"], *old[3:]]
        try:
            check_seal(seal)
        except (OSError, ValueError):
            durable_json(progress, dict(batch=batch, status="invalidated", request_sha256=rid))
            raise
        code = int(any(r["status"] == "failed" for r in tools.values()))
        report = temp / "report"
        native_dirs = {}
        for stored_tool in request["selected"]:
            c_tool = canonical_tool(stored_tool)
            if c_tool == "degap" and tools.get("degap", {}).get("attempt"):
                cand_native = layout.path(
                    f"04_refinement/automatic/telomere/{base}/degap/02_jobs/{tools['degap']['attempt']}/native"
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
        tx = Transaction(layout, lock, batch)
        report_rel = "06_report/04_telomere/" + batch
        tx.add(report_rel, report)
        immutable_variants = {}
        for key, (final, patch) in variants.items():
            inv = inventory(final)
            rel = "05_final/details/telomere/" + key
            name = layout.result_prefix + "." + key + ".fa"
            sha = inv["files"]["assembly.fa"]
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
            for fname in ("provenance.json", "final_path.json", "sources.tsv", "ends.tsv"):
                os.link(final / fname, imm_stage / fname)
            if patch_sha is not None:
                os.link(patch_file, imm_stage / "patches.fa")
            imm_inv = inventory(imm_stage)
            imm_rel = f"{HOME}/publications/{batch}/{key}"
            tx.add(imm_rel, imm_stage)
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
            prior = published.get(key)
            expected = prior["inventory"] if prior else None
            _inspect_entry(layout, name, sha, final / "assembly.fa")
            direct = temp / name
            os.link(final / "assembly.fa", direct)
            tx.add(rel, final, expected)
            tx.add("05_final/" + name, direct, expected["files"]["assembly.fa"] if expected else None)
            owner = f"{OWNERS}/{name}.json"
            staged = temp / (key + ".owner")
            durable_json(staged, {"next": sha})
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
            private = f"{HOME}/publication/{key}.json"
            previous = layout.path(private)
            if prior and json.loads(previous.read_bytes()) != prior:
                raise ValueError("changed prior telomere publication")
            staged = temp / (key + ".pub")
            durable_json(staged, pub)
            tx.add(private, staged, identity(previous) if prior else None)
            published[key] = pub
            n = tools[key.rsplit("-", 1)[1]]["accepted"]
            catalog[key][3:] = ["extended" if n else "unchanged_from_parent", str(n), name, sha, batch]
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
            schema="cgat.telomere-batch.v2",
            batch=batch,
            request_sha256=rid,
            run_id=run_id,
            parent=lineage,
            seal=seal,
            report=report_rel,
            report_files=tx.entries[0]["next"],
            collection=None,
            archive_sha256=None,
            anchor_certified=anchor_cert is not None,
            immutable_variants=immutable_variants,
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
        tx.commit(lambda: check_seal(seal))
        durable_json(
            progress,
            dict(
                batch=batch,
                status="partial_failure"
                if code and variants
                else "failed"
                if code
                else counts["skip"] or "published",
                tools=tools,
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
