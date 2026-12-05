#!/usr/bin/env python3
"""Re-render an existing Server report without running tools or opening genome FASTAs."""

import argparse
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

sys.dont_write_bytecode = True
from render_manual_report import render_batch
from refinement_commit import current_publication
from render_refinement_report import render_tool_pages, render_failure
from render_overview_report import render_overview
from render_server_report import render as render_lgz
from render_telomere_report import render_zero_gap_degap_report
from report_inventory import physical, obj
from report_lgz_data import _maybe_refresh_step_evidence
from report_overview_data import build_overview_view_model, BATCH
from report_privacy import hide_paths, private_reads, public_inputs, recipe_paths
from run_orchestration import sha256_file
from telomere_native_reports import build_telomere_native_views
from telomere_report import re_render_batch as re_render_telomere_batch
from workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES, relative_path


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def dump(path, data):
    put(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def private_paths(layout):
    paths = set()
    root = layout.root
    for rel in (layout.relative("report") + "/inputs.json", layout.relative("metadata/report_inputs.json")):
        if physical(root, rel).is_file():
            paths.update(private_reads(obj(root, rel)))
    if layout.version == 2:
        config = ".runtime/refinement/config.json"
        if physical(root, config).is_file():
            paths.update(private_reads({}, obj(root, config).get("groups")))
    return sorted(paths, key=len, reverse=True)


def copy_lgz(layout, dest, paths):
    base = layout.relative("report")
    source = physical(layout.root, base)
    if not source.exists():
        return
    for path in source.rglob("*.json"):
        rel = path.relative_to(source).as_posix()
        p = physical(layout.root, base + "/" + rel)
        if not p.is_file():
            raise ValueError("non-regular LGZ report member")
        data = json.loads(p.read_text(encoding="utf-8"))
        if rel in ("steps/grt-step1.json", "steps/grt-step2.json") and data.get("status") == "success":
            _maybe_refresh_step_evidence(layout.root, "step1" if rel.endswith("step1.json") else "step2", data.get("facts"))
        dump(dest / rel, public_inputs(data, paths) if rel == "inputs.json" else hide_paths(data, paths))
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("render_server_report.py"), dest / "render_report.py")
    render_lgz(dest)


def copy_tool(layout, tool, source, dest, private):
    root = layout.root
    rel = source.relative_to(root).as_posix()
    manifest = obj(root, rel + "/manifest.json")
    summary = obj(root, rel + "/summary.json")
    run = summary["run_id"]
    files = manifest["files"]
    recipe = summary.get("execution", {}).get("recipe", {})
    private = sorted(set(private) | set(recipe_paths(recipe)), key=len, reverse=True)
    if (
        summary["tool"] != tool
        or not re.fullmatch(r"[\w.-]+", run)
        or not {"report.html", "summary.json"} <= files.keys()
    ):
        raise ValueError("invalid source report identity")
    receipt = current_publication(root, tool, verify=False)
    if receipt and (
        run != receipt["run_id"]
        or sha256_file(source / "manifest.json") != receipt["areas"]["report"]["new"]["files"]["manifest.json"]
    ):
        raise ValueError("source report does not match publication receipt")
    native_redacted = False
    for name, sha in files.items():
        if not (
            name in ("final_path.json", "summary.json") or name.startswith(("assets/", "native_visualization/"))
        ):
            continue
        p = physical(root, rel + "/" + name)
        if not p.is_file() or sha256_file(p) != sha:
            raise ValueError("changed report member: " + name)
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith(".json") and not name.startswith("native_visualization/"):
            dump(target, hide_paths(json.loads(p.read_text()), private))
        elif private:
            raw = p.read_bytes()
            replaced = raw
            for secret in private:
                replaced = replaced.replace(secret.encode(), b"[private reads]")
            if name.startswith("native_visualization/") and replaced != raw:
                native_redacted = True
            target.write_bytes(replaced)
        else:
            shutil.copyfile(p, target)
    if native_redacted and (dest / "native_visualization/manifest.json").is_file():
        nv_root = dest / "native_visualization"
        dump(
            nv_root / "manifest.json",
            dict(
                schema="cgat.detached-native-report-view.v1",
                tool=tool,
                source_native_manifest_sha256=sha256_file(physical(source, "native_visualization/manifest.json")),
                private_reads_redacted=True,
                files={
                    "native_visualization/" + f.relative_to(nv_root).as_posix(): sha256_file(f)
                    for f in sorted(nv_root.rglob("*"))
                    if f.is_file() and f.name != "manifest.json"
                },
            ),
        )
    summary = obj(dest, "summary.json")
    if summary.get("schema") == "cgat.refinement-failure-report":
        put(dest / "report.html", render_failure(summary))
        return
    code = TOOL_DIRECTORIES[tool]
    expected = manifest["binding"]["provenance_sha256"]
    for logical in (
        f"05_final/{code}/provenance.json",
        f".runtime/refinement/{code}/{run}/final/provenance.json",
        f"04_refinement/{code}/04_accepted/{run}/provenance.json",
    ):
        rel = layout.relative(logical)
        p = physical(root, rel)
        if p.is_file() and sha256_file(p) == expected:
            break
    else:
        raise ValueError("no manifest-bound provenance for " + tool)
    prov = obj(root, rel)
    if prov["run_id"] != run or prov["tool"] != tool:
        raise ValueError("provenance identity mismatch")
    for name, html in render_tool_pages(
        summary, hide_paths(prov, private), obj(dest, "final_path.json"), summary["artifacts"]
    ):
        put(dest / relative_path(name), html)


def copy_zero_gap_degap(layout, vm, dest, private):
    """Materialize a clean DEGAP (GapFiller) report when input q3 already has 0 internal gaps."""
    root = layout.root
    if (dest / "02_refinement/01_degap").exists():
        return
    src = physical(root, "06_report/02_refinement/degap")
    job_file = src / "job.json" if src.is_dir() else None
    if not job_file or not job_file.is_file():
        return
    job_data = hide_paths(obj(root, "06_report/02_refinement/degap/job.json"), private)
    if job_data.get("status") != "no_remaining_gaps":
        return
    dst = dest / "02_refinement/degap"
    dump(dst / "job.json", job_data)
    sb_rel = "06_report/02_refinement/degap/source-batch.json"
    if physical(root, sb_rel).is_file():
        dump(dst / "source-batch.json", hide_paths(obj(root, sb_rel), private))
    ws_name = (vm.get("meta") or {}).get("workspace_name") or ""
    put(dst / "report.html", render_zero_gap_degap_report(job_data, workspace_name=ws_name, include_overview_link=True))
    dump(
        dst / "manifest.json",
        {
            "schema": "cgat.detached-zero-gap-tool-report.v1",
            "tool": "degap",
            "files": {
                f.relative_to(dst).as_posix(): sha256_file(f)
                for f in sorted(dst.rglob("*"))
                if f.is_file() and f.name != "manifest.json"
            },
        },
    )
    for t in (vm.get("refinement_summary") or {}).get("tools") or []:
        if t.get("tool") == "degap" and not t.get("degap_global_href"):
            t["degap_global_href"] = "02_refinement/degap/report.html"


def copy_telomere(layout, vm, dest, private):
    """Copy, redact, and re-render 04_telomere/<batch> reports with the current CGAT renderer."""
    root = layout.root
    tel_root = physical(root, "06_report/04_telomere")
    if not tel_root.is_dir():
        return
    for folder in sorted(tel_root.iterdir()):
        if not folder.is_dir() or not BATCH.fullmatch(folder.name):
            continue
        batch = folder.name
        comp_rel = f"06_report/04_telomere/{batch}/comparison.json"
        if not physical(root, comp_rel).is_file():
            continue
        comp_data = hide_paths(obj(root, comp_rel), private)
        if comp_data.get("batch") != batch:
            raise ValueError("telomere comparison batch identity mismatch")
        dst_batch = dest / "04_telomere" / batch
        dump(dst_batch / "comparison.json", comp_data)

        tsv_rel = f"06_report/04_telomere/{batch}/telomere_comparison.tsv"
        tsv_src = physical(root, tsv_rel)
        if tsv_src.is_file():
            raw_tsv = tsv_src.read_text(encoding="utf-8")
            for secret in private:
                raw_tsv = raw_tsv.replace(secret, "[private reads]")
            put(dst_batch / "telomere_comparison.tsv", raw_tsv)

        for extra_file in sorted(folder.glob("*.json")):
            if extra_file.name in ("comparison.json", "manifest.json"):
                continue
            e_rel = f"06_report/04_telomere/{batch}/{extra_file.name}"
            dump(dst_batch / extra_file.name, hide_paths(obj(root, e_rel), private))

        # Copy or build DEGAP (TelSeeker) native visualization if available
        src_nv = folder / "degap" / "native_visualization"
        dst_degap = dst_batch / "degap"
        if src_nv.is_dir() and (src_nv / "manifest.json").is_file():
            nv_dst = dst_degap / "native_visualization"
            for p in sorted(src_nv.rglob("*")):
                if not p.is_file() or p.name == "manifest.json":
                    continue
                rel_p = p.relative_to(src_nv).as_posix()
                out_p = nv_dst / rel_p
                out_p.parent.mkdir(parents=True, exist_ok=True)
                raw_b = p.read_bytes()
                for secret in private:
                    raw_b = raw_b.replace(secret.encode("utf-8"), b"[private reads]")
                out_p.write_bytes(raw_b)
            orig_nv_m = obj(root, f"06_report/04_telomere/{batch}/degap/native_visualization/manifest.json")
            orig_nv_m["files"] = {
                "native_visualization/" + f.relative_to(nv_dst).as_posix(): sha256_file(f)
                for f in sorted(nv_dst.rglob("*"))
                if f.is_file() and f.name != "manifest.json"
            }
            dump(nv_dst / "manifest.json", hide_paths(orig_nv_m, private))
        else:
            parent_id = str((comp_data.get("parent") or {}).get("parent_id") or "")
            degap_rec = (comp_data.get("tools") or {}).get("degap") or {}
            attempt = degap_rec.get("attempt")
            if parent_id and isinstance(attempt, str) and re.fullmatch(r"[0-9a-f]{32}", attempt):
                cand_rel = f"04_refinement/automatic/telomere/{parent_id}/degap/02_jobs/{attempt}/native"
                try:
                    cand_dir = physical(root, cand_rel)
                except (OSError, ValueError):
                    cand_dir = None
                if cand_dir and cand_dir.is_dir():
                    dst_degap.mkdir(parents=True, exist_ok=True)
                    build_telomere_native_views(cand_dir, dst_degap, private)

        re_render_telomere_batch(dst_batch, include_overview_link=True)
        if vm.get("telomere_batch") == batch or not vm.get("telomere_batch"):
            if vm.get("telomere_batch") == batch:
                vm["telomere_summary"] = comp_data


def detach(vm, destination):
    """Only hyperlink pages actually present in the detached tree."""

    def walk(data):
        if isinstance(data, list):
            for row in data:
                walk(row)
        if isinstance(data, dict):
            for key, value in data.items():
                if key == "links" and isinstance(value, dict):
                    data[key] = {k: v for k, v in value.items() if internal(v)}
                elif key == "href" or key.endswith("_href"):
                    if not internal(value):
                        data[key] = None
                else:
                    walk(value)

    def internal(value):
        try:
            return bool(value and physical(destination, value).is_file())
        except (OSError, ValueError):
            return False

    walk(vm)


def regenerate(root, output, *, recover_gap_positions=False):
    layout = WorkspaceLayout.detect(root)
    root = layout.root
    output = Path(output).absolute()
    if (
        output.resolve().is_relative_to(root)
        or root.is_relative_to(output.resolve())
        or any(p.is_symlink() for p in (output, *output.parents))
    ):
        raise ValueError("output must be a separate, non-symlinked directory outside the source")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("output is not empty")
    if (
        not physical(root, layout.relative("report") + "/manifest.json").is_file()
        and not physical(root, "06_report/manual_refinement.json").is_file()
        and not physical(root, "06_report/report.html").is_file()
    ):
        raise ValueError("no existing Server report to regenerate")
    vm = build_overview_view_model(root, recover_gap_positions=recover_gap_positions)
    from server_report_collect import optional_resource_profile
    lgz = vm["lgz_summary"]
    profile = optional_resource_profile(layout, lgz.get("run_id"), detached=True)
    if profile is not None:
        lgz.setdefault("timing", {})["resource_profile"] = profile
    private = private_paths(layout)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        dest = Path(temp) / "report"
        dest.mkdir()
        copy_lgz(layout, dest / "01_lgz", private)
        if (dest / "01_lgz/report.html").is_file():
            vm["lgz_summary"]["href"] = "01_lgz/report.html"
        for tool, code in TOOL_DIRECTORIES.items():
            rel = "06_report/02_refinement/" + code
            src = physical(root, rel)
            if src.is_dir():
                dst = dest / "02_refinement" / code
                copy_tool(layout, tool, src, dst, private)
                # Detached output is never a replacement publication receipt.
                dump(
                    dst / "manifest.json",
                    dict(
                        schema="cgat.detached-tool-report.v1",
                        tool=tool,
                        source_report_manifest_sha256=sha256_file(physical(src, "manifest.json")),
                        files={
                            f.relative_to(dst).as_posix(): sha256_file(f)
                            for f in sorted(dst.rglob("*"))
                            if f.is_file()
                        },
                    ),
                )
        compare = physical(root, "06_report/03_comparison")
        if compare.is_dir():
            for folder in sorted(compare.iterdir()):
                if not BATCH.fullmatch(folder.name):
                    continue
                for name in ("comparison.json", "original_gaps.json", "gap_comparison.tsv"):
                    rel = "03_comparison/" + folder.name + "/" + name
                    p = physical(root, "06_report/" + rel)
                    if p.is_file():
                        target = dest / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if name == "comparison.json":
                            data = obj(root, "06_report/" + rel)
                            if data.get("batch_id") != folder.name:
                                raise ValueError("comparison batch identity mismatch")
                            # Old reports stored entire selections, including ignored files.
                            for row in data.get("tools", []):
                                row.pop("input_selection", None)
                                row["reads"] = [
                                    {k: r[k] for k in ("technology", "sha256") if k in r}
                                    for r in row.get("reads", [])
                                    if isinstance(r, dict)
                                ]
                            dump(target, hide_paths(data, private))
                        else:
                            shutil.copyfile(p, target)
        entries = []
        for b in vm["manual_summary"]["batches"]:
            bid = b["batch_sha256"]
            summary = obj(root, b["summary_relpath"])
            group = summary.get("reads", {})
            secrets = private + [r["path"] for rs in group.values() for r in rs if r.get("path")]
            summary = hide_paths(summary, secrets)
            summary["reads"] = {
                k: [{f: r.get(f) for f in ("technology", "sha256")} for r in rs] for k, rs in group.items()
            }
            folder = dest / "manual" / bid
            dump(folder / "summary.json", summary)
            put(
                folder / "report.html",
                render_batch(
                    summary, {"Overview / 总览": "../../report.html#manual-refinement", "Summary": "summary.json"}
                ),
            )
            b["report_href"] = f"manual/{bid}/report.html"
            entries.append(dict(summary=summary, links={"Batch report / 批次报告": b["report_href"]}))
        copy_zero_gap_degap(layout, vm, dest, private)
        copy_telomere(layout, vm, dest, private)
        detach(vm, dest)
        html = render_overview(vm)
        if entries:
            from refine_report import INDEX_SCHEMA

            dump(
                dest / "manual_refinement.json",
                dict(
                    schema=INDEX_SCHEMA,
                    batches=[
                        {
                            **{k: e["summary"].get(k) for k in ("batch_sha256", "completed_at", "report_status")},
                            "results": [
                                {
                                    **{k: r.get(k) for k in ("tool", "version", "status")},
                                    "patch": {} if r.get("patch") is not None else None,
                                }
                                for r in e["summary"]["results"]
                            ],
                        }
                        for e in entries
                    ],
                ),
            )
        put(dest / "report.html", html)
        dump(dest / "overview_view_model.json", vm)
        dest.replace(output)
    return output


def refresh_in_place(layout, lock):
    """Refresh only the receipt-bound 06_report/report.html in place, embedding validated final telemetry."""
    from refinement_jobs_index import refresh_after_delivery
    from report_overview_data import current_completion
    from server_report_collect import optional_resource_profile

    if layout.version != 2:
        raise ValueError("legacy workspaces have no sealed overview; use --out-dir")
    lgz = obj(layout.root, layout.relative("report") + "/manifest.json")
    completion = current_completion(layout, lgz["run_id"], recover=True)
    if not completion:
        raise ValueError("no sealed automatic batch; use --out-dir")
    run = Path(completion).stem
    profile = optional_resource_profile(layout, lgz["run_id"], detached=True)
    result = refresh_after_delivery(
        layout.root, run, lock, verify_content=False, resource_profile=profile
    )
    if profile is not None:
        import resource_telemetry

        resource_telemetry.rebind_after_overview_refresh(layout.root, run)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", type=Path, required=True)
    parser.add_argument('--recover-gap-positions', action='store_true', help='With --out-dir, read published FASTAs when historical statistics lack gap coordinates')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--out-dir", type=Path)
    group.add_argument(
        "--in-place",
        action="store_true",
        help="Refresh only the receipt-bound overview, never rewrite immutable tool reports",
    )
    args = parser.parse_args(argv)
    if args.out_dir:
        print(regenerate(args.server_dir, args.out_dir, recover_gap_positions=args.recover_gap_positions))
        return
    if args.recover_gap_positions:
        parser.error('--recover-gap-positions requires --out-dir')
    from run_all_runner import WorkspaceLock, new_run_id

    layout = WorkspaceLayout.detect(args.server_dir)
    if layout.version != 2:
        raise ValueError("legacy workspaces have no sealed overview; use --out-dir")
    lock = WorkspaceLock(layout.root, new_run_id())
    lock.acquire()
    try:
        refresh_in_place(layout, lock)
    finally:
        lock.release()


if __name__ == "__main__":
    main()
