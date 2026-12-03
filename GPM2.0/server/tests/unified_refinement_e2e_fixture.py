"""Produce genuine Server v2 Full/Light/auto-patch artifacts (Gap+Tel and Tel-only, Mode A and Mode C)
for cross-stack Server -> Rust App E2E verification."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TESTS_DIR))

from job_final_catalog import publish_catalog
from lgz_final import publish_baseline
from project_auto_patch import publish_auto_patch, validate_auto_patch
from project_delivery_publish import publish_current
from refinement_batch import publish_batch
from refinement_bundle_fixture import create
from refinement_reports import build_tool_report
from run_all_runner import WorkspaceLock
from run_orchestration import sha256_file
from telomere_baseline import scan
from telomere_batch import run as run_tel_batch
from telomere_config import save as save_tel_request
from telomere_path import Genome
from workspace_layout import WorkspaceLayout

RULES = [dict(motif="TTAGGG", chromosome_min_repeat=3, rule_id="animal")]
TRACT_DEGAP = b"TTAGGG" * 5
TRACT_TELOCLIP = b"TTAGGG" * 7
SUPPORT_MULTI = dict(
    support_tier="multi_molecule",
    bindings=[
        dict(original_id="m1/100/ccs", input_sha256="1" * 64, platform="hifi", conversion="a" * 64, record_index=1),
        dict(original_id="m2/200/ccs", input_sha256="1" * 64, platform="hifi", conversion="a" * 64, record_index=2),
    ],
)


def _setup_report(layout: WorkspaceLayout) -> None:
    report = layout.path("report")
    report.mkdir(parents=True, exist_ok=True)
    for name, value in [
        ("manifest.json", "{}"),
        ("report.html", "<html><main>base</main></html>"),
        ("render_report.py", "# fixture"),
    ]:
        (report / name).write_text(value, encoding="utf-8")
    ov = layout.path("06_report/report.html")
    ov.parent.mkdir(parents=True, exist_ok=True)
    ov.write_text("<main>sealed automatic report\n</main>", encoding="utf-8")
    comp = layout.path(".runtime/refinement/completions/gap-base.json")
    comp.parent.mkdir(parents=True, exist_ok=True)
    comp.write_text(json.dumps({"overview_files": {"06_report/report.html": sha256_file(ov)}}), encoding="utf-8")


def _setup_tel_inputs(layout: WorkspaceLayout, scratch: Path) -> Path:
    with Genome(layout.path("05_final/00_lgz/assembly.fa"), scratch) as g:
        sigs = scan(g, RULES)
    tpath = layout.path("grt/evidence/step3/terminal_status.tsv")
    tpath.parent.mkdir(parents=True, exist_ok=True)
    lines = ["chr\tterminal\tfinal_status\tmatched_rule_ids_json"]
    for k, sig in sigs.items():
        c, s = k.rsplit(".", 1)
        term = "5prime" if s == "L" else "3prime"
        st = "already_present" if sig["present"] else "unresolved"
        lines.append(f"{c}\t{term}\t{st}\t{json.dumps(sig['matched_rule_ids'])}")
    tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    read_file = scratch / "hifi.fa"
    read_file.write_text(">r1\nACGT\n", encoding="utf-8")
    return read_file


def generate_mode_a_gap_plus_tel(dest: Path) -> dict:
    root = dest / "mode_a_job"
    scratch = dest / "mode_a_scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    first, _, _ = create(
        root,
        with_source_evidence=True,
        job_outputs=True,
        project_delivery=True,
        tool="tgsgapcloser",
        sequence="GTTTAC",
    )
    layout = WorkspaceLayout.detect(root)
    _setup_report(layout)
    lock = WorkspaceLock(root, "e2e-mode-a")
    lock.acquire()
    try:
        publish_baseline(root, lock)
        publish_catalog(root, lock, "1" * 32, {})
        read_file = _setup_tel_inputs(layout, scratch)

        # Publish Gap variant (tgsgapcloser)
        batch = {
            "batch_id": "2" * 32,
            "status": "staged",
            "exit_code": 0,
            "tools": {
                "tgsgapcloser": {
                    "status": "staged",
                    "run_id": first["run_id"],
                    "report": build_tool_report(root, first),
                }
            },
        }
        completed = publish_batch(root, lock, {"batch": batch, "staged_results": {"tgsgapcloser": first}, "exit_code": 0})
        if completed["exit_code"]:
            raise RuntimeError(f"publish_batch failed: {completed}")
        from refine_report import automatic_overview_digest
        comp = layout.path(".runtime/refinement/completions/gap-base.json")
        comp.write_text(
            json.dumps({
                "batch_id": batch["batch_id"],
                "overview_files": {"06_report/report.html": automatic_overview_digest(layout.path("06_report/report.html"))},
            }),
            encoding="utf-8",
        )
        publish_catalog(root, lock, batch["batch_id"], batch["tools"])
        gap_sha = publish_auto_patch(root, lock)
        validate_auto_patch(layout, gap_sha)
        publish_current(root, lock)

        # Publish Tel variants (degap + teloclip) on parent=gap:tgsgapcloser
        req = save_tel_request(
            root,
            {"--telomere-tools": [["degap,teloclip"]], "--baseline": [["gap:tgsgapcloser"]]},
            "tel-e2e-1",
            {"hifi": [str(read_file)], "ont": []},
            standalone=True,
        )

        def fake_census(l, q3, parent):
            before = scan(parent, RULES)
            q3s = scan(q3, RULES)
            chrom = next(iter(parent.records))
            targets = [f"{chrom}.R"]
            return RULES, {
                "motif": "TTAGGG",
                "counts": {"TTAGGG": 1},
                "targets": targets,
                "q3": q3s,
                "before": before,
                "discordant": [],
                "q3_status": {k: ("unresolved" if k in targets else "already_present") for k in before},
                "skip": None,
            }

        def fake_execute(tool, l, job_dir, parent, counts, groups, threads):
            chrom = next(iter(parent.records))
            tract = TRACT_DEGAP if tool == "degap" else TRACT_TELOCLIP
            cand = job_dir / f"proposal_{tool}.fa"
            with cand.open("wb") as out:
                for c, (_, n, hdr) in parent.records.items():
                    seq = parent.seq(c, 0, n) + (tract if c == chrom else b"")
                    out.write(hdr + b"\n" + seq + b"\n")
            return (
                cand,
                "completed",
                {f"{chrom}.R": dict(net=len(tract), **SUPPORT_MULTI)},
                {"recipe": f"cgat.tel.{tool}.v1"},
            )

        with (
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.execute", side_effect=fake_execute),
        ):
            rc = run_tel_batch(layout, lock, req, 1, integrated=False)
            if rc != 0:
                raise RuntimeError(f"run_tel_batch failed with rc={rc}")
        publish_current(root, lock)
        import zipfile
        auto_patch_path = root / "07_delivery" / f"{layout.result_prefix}.auto.patch.zip"
        with zipfile.ZipFile(auto_patch_path) as zf:
            gen = json.loads(zf.read("auto_refinement.json").decode("utf-8"))["generation"]
        return {
            "mode": "A",
            "full_zip": str(root / "07_delivery" / f"{layout.result_prefix}.full.zip"),
            "light_zip": str(root / "07_delivery" / f"{layout.result_prefix}.light.zip"),
            "auto_patch": str(auto_patch_path),
            "generation": gen,
            "degap_r_suffix": TRACT_DEGAP.decode("ascii"),
            "teloclip_r_suffix": TRACT_TELOCLIP.decode("ascii"),
        }
    finally:
        lock.release()


def generate_mode_a_tel_only(dest: Path) -> dict:
    root = dest / "mode_a_tel_only_job"
    scratch = dest / "mode_a_tel_only_scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    create(root, with_source_evidence=True, job_outputs=True, project_delivery=True, sequence="GTNNAC")
    layout = WorkspaceLayout.detect(root)
    _setup_report(layout)
    lock = WorkspaceLock(root, "e2e-tel-only")
    lock.acquire()
    try:
        publish_baseline(root, lock)
        publish_catalog(root, lock, "1" * 32, {})
        read_file = _setup_tel_inputs(layout, scratch)

        req = save_tel_request(
            root,
            {"--telomere-tools": [["teloclip"]], "--baseline": [["lgz"]]},
            "tel-only-e2e",
            {"hifi": [str(read_file)], "ont": []},
            standalone=True,
        )

        def fake_census(l, q3, parent):
            before = scan(parent, RULES)
            q3s = scan(q3, RULES)
            chrom = next(iter(parent.records))
            targets = [f"{chrom}.R"]
            return RULES, {
                "motif": "TTAGGG",
                "counts": {"TTAGGG": 1},
                "targets": targets,
                "q3": q3s,
                "before": before,
                "discordant": [],
                "q3_status": {k: ("unresolved" if k in targets else "already_present") for k in before},
                "skip": None,
            }

        def fake_execute(tool, l, job_dir, parent, counts, groups, threads):
            chrom = next(iter(parent.records))
            cand = job_dir / "proposal_tc.fa"
            with cand.open("wb") as out:
                for c, (_, n, hdr) in parent.records.items():
                    seq = parent.seq(c, 0, n) + (TRACT_TELOCLIP if c == chrom else b"")
                    out.write(hdr + b"\n" + seq + b"\n")
            return (
                cand,
                "completed",
                {f"{chrom}.R": dict(net=len(TRACT_TELOCLIP), **SUPPORT_MULTI)},
                {"recipe": "cgat.tel.teloclip.v1"},
            )

        with (
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.execute", side_effect=fake_execute),
        ):
            rc = run_tel_batch(layout, lock, req, 1, integrated=False)
            if rc != 0:
                raise RuntimeError(f"run_tel_batch tel_only failed with rc={rc}")
        publish_current(root, lock)
        import zipfile
        auto_patch_path = root / "07_delivery" / f"{layout.result_prefix}.auto.patch.zip"
        with zipfile.ZipFile(auto_patch_path) as zf:
            gen = json.loads(zf.read("auto_refinement.json").decode("utf-8"))["generation"]
        return {
            "mode": "A_tel_only",
            "full_zip": str(root / "07_delivery" / f"{layout.result_prefix}.full.zip"),
            "light_zip": str(root / "07_delivery" / f"{layout.result_prefix}.light.zip"),
            "auto_patch": str(auto_patch_path),
            "generation": gen,
            "teloclip_r_suffix": TRACT_TELOCLIP.decode("ascii"),
        }
    finally:
        lock.release()


def main() -> None:
    dest = Path(sys.argv[1]).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    summary = {
        "mode_a_gap_plus_tel": generate_mode_a_gap_plus_tel(dest),
        "mode_a_tel_only": generate_mode_a_tel_only(dest),
    }
    (dest / "e2e_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
