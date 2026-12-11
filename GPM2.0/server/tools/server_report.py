#!/usr/bin/env python3
"""Record and deliver a portable report for prepare.sh and run_all.sh."""
from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


from delivery_archive import (
    archive_options, attach_tar_report, create_archive, validate_frame, validate_tar_archive,
)

import argparse
import contextlib
import os

try:
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    from .runtime_verification import strict_verify
import re
import shutil
import sys
import uuid
import zipfile
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from report_privacy import hide_paths, private_reads, public_inputs
from backbone_report import refinement_stage, run_overview, stages
from server_report_collect import (
    capture_final, collect_lgz_result, collect_unit, final_summary,
    has_committed_lgz_completion, inputs, lgz_snapshot_matches_workspace,
)
from workspace_layout import WorkspaceLayout
from server_report_io import layout_descriptor, timing_summary, SCHEMA, digest, local_path, now, read_json, write_json
from render_server_report import project_report_facts, render
from run_resources import read_resources
from run_orchestration import LGZ_PREPARE_IDS

TITLES = {
    "prepare": "输入准备", "assign": "染色体归属与排列",
    "q0_evidence": "q0 候选与补充比对证据", **dict.fromkeys(LGZ_PREPARE_IDS, "LGZ · 构建 q0 与供体"),
    "grt_step1": "Step1 · 补丁验证与处理分支", "grt_step2": "Step2 · 结构修正与优化填补",
    "grt_step3": "Step3 · 端粒处理与最终路径", "grt_step12": "Step1 / Step2",
    "finalize_evidence": "证据整理与结果校验", "package_full": "完整包交付",
    "package_light": "Light 轻量包交付",
    "step1": "Step1 · 补丁验证与处理分支", "step2": "Step2 · 结构修正与优化填补",
    "step3": "Step3 · 端粒处理",
}



def title(unit_id: str) -> str:
    if unit_id.startswith("ref:"):
        return "参考比对 · " + unit_id[4:]
    if unit_id.startswith("q0_chr:"):
        return "q0 候选比对 · " + unit_id.split(":", 1)[1]
    if unit_id.startswith("chr:"):
        return "染色体比对与注释 · " + unit_id[4:]
    return TITLES.get(unit_id, unit_id)


def fresh_directory(root: Path, history=None) -> Path:
    report = workspace_join(root, "report")
    if report.exists():
        previous = read_json(report / "manifest.json", {})
        # Archive rather than overwrite records from previous invocations.
        archive = workspace_join(root, ".report_history", str(previous.get("run_id", "unknown")) + "-" + uuid.uuid4().hex[:8])
        archive.parent.mkdir(parents=True, exist_ok=True)
        report.rename(archive)
        if history is not None:
            history.append(archive)
    (report / "steps").mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name("render_server_report.py"), report / "render_report.py")
    return report


def step_record(run_id: str, unit_id: str, **values) -> dict:
    return {"schema_version": SCHEMA, "run_id": run_id, "stage_id": unit_id,
            "title": title(unit_id), "recorded_at": now(), **values}


def record_lgz_result(root: Path, result: dict) -> None:
    """Called at publication, before later stages can reconcile these events."""
    run_id = os.environ.get("GPM_REPORT_RUN_ID")
    unit_id = os.environ.get("GPM_REPORT_UNIT_ID")
    if not run_id or not unit_id:
        return
    report = workspace_join(root, "report")
    manifest = read_json(report / "manifest.json", {})
    if manifest.get("run_id") != run_id:
        raise ValueError("report invocation does not match the running LGZ stage")
    path = report / "steps" / ("grt-" + result["stage"] + ".json")
    if path.exists():
        return  # First publication is immutable, including during republishing.
    write_json(path, step_record(run_id, result["stage"], parent_unit=unit_id,
                               status="success", execution="see_parent_unit",
                               facts=project_report_facts(collect_lgz_result(root, result))))


POST_LGZ_ONLY_UNITS = frozenset({
    "finalize_evidence", "refinement", "telomere_refinement", "package_full", "package_light",
})
LGZ_FINAL_SNAPSHOT_UNITS = frozenset({"grt_step3", "backbone_baseline"})
_SNAPSHOT_SUMMARY_KEYS = (
    "schema_version", "run_id", "available", "final_path", "final_q_version", "events",
    "sequence_versions", "q0_construction", "source_contribution_bp",
    "explicit_connector_segments", "annotations", "facts_source_run_id",
)


def _extract_final_snapshot(source: Path, expected_run_id: str | None = None) -> dict | None:
    """Read a valid final snapshot (or complete final summary) from an archived report directory."""
    manifest = read_json(source / "manifest.json", {})
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA:
        return None
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or not run_id or (expected_run_id and run_id != expected_run_id):
        return None
    snapshot = read_json(source / "final_snapshot.json", {})
    if (
        isinstance(snapshot, dict)
        and snapshot.get("schema_version") == SCHEMA
        and snapshot.get("run_id") == run_id
    ):
        return snapshot
    summary = read_json(source / "final_summary.json", {})
    if (
        isinstance(summary, dict)
        and summary.get("schema_version") == SCHEMA
        and summary.get("run_id") == run_id
        and summary.get("available") is True
        and isinstance(summary.get("final_path"), dict)
        and summary["final_path"].get("chromosomes")
        and isinstance(summary.get("sequence_versions"), dict)
        and summary["sequence_versions"]
    ):
        return {k: summary[k] for k in _SNAPSHOT_SUMMARY_KEYS if k in summary}
    return None


def _find_unit_in_report(source: Path, unit_id: str, preferred_filename: str | None = None) -> tuple[dict | None, str | None]:
    """Locate a valid unit step record with facts inside an archived report directory."""
    manifest = read_json(source / "manifest.json", {})
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA:
        return None, None
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None, None
    candidates: list[str] = []
    if preferred_filename and re.fullmatch(r"steps/\d+\.json", preferred_filename):
        candidates.append(preferred_filename)
    for rel in manifest.get("steps") or []:
        if isinstance(rel, str) and re.fullmatch(r"steps/\d+\.json", rel) and rel not in candidates:
            candidates.append(rel)
    for rel in candidates:
        record = read_json(source / rel, {})
        if not isinstance(record, dict):
            continue
        if (
            record.get("schema_version") != SCHEMA
            or record.get("run_id") != run_id
            or record.get("stage_id") != unit_id
            or not isinstance(record.get("facts"), dict)
        ):
            continue
        usable = (
            record.get("status") == "success"
            or (
                record.get("status") == "skipped"
                and record.get("not_executed_reason") == "upstream_of_breakpoint"
                and bool(record.get("facts_source_run_id"))
            )
        )
        if usable:
            return record, run_id
    return None, None


class ReportSession:
    def __init__(self, root: Path, units, run_id: str, *, trust_prefix=False):
        self.layout = WorkspaceLayout.detect(root)
        self.root = root
        history = []
        self.report = fresh_directory(root, history)
        self.previous_report = history[0] if history else None
        self._prior_candidates: list[Path] | None = None
        self._verified_lgz_source: tuple[Path | None, str | None, dict | None] | None = None
        self.trust_prefix = trust_prefix
        self.run_id = run_id
        saved = read_json(workspace_join(root, "metadata/report_inputs.json"))
        if trust_prefix:
            previous = read_json(self.previous_report / "inputs.json", {}) if self.previous_report else {}
            current_inputs = (saved or previous).get("facts", {}).copy()
            if "entry_overview" not in current_inputs:
                from server_report_collect import project_entry
                current_inputs["entry_overview"] = project_entry(current_inputs, current_inputs.get("backbone_entry"))
        else:
            current_inputs = inputs(root)
        if saved is None:
            saved = {"schema_version": SCHEMA, "provenance": "reconstructed_at_run_start",
                     "notes": ["该工作目录没有准备阶段记录；原始命令和准备时间未知。"],
                     "facts": current_inputs}
        else:
            prepared_inputs = saved.get("facts", {})
            if prepared_inputs != current_inputs:
                saved["preparation_snapshot"] = prepared_inputs
                saved.setdefault("notes", []).append("工作目录的输入或参数与准备阶段快照不同；本报告统计已按运行开始时的实际文件重新计算。")
            saved["facts"] = current_inputs
        if trust_prefix:
            saved["input_observation"] = "prior_snapshot_not_rescanned"
        saved["preparation_id"] = saved.get("run_id")
        saved["run_id"] = run_id
        request = read_json(self.layout.path(f".runtime/refinement/requests/{run_id}.json"), {}) if self.layout.version == 2 else {}
        if 'groups' in request:
            saved['facts']['typed_reads'] = [{'technology': tech, 'file_count': len(files)}
                for tech, files in request['groups'].items() if tech in ('hifi','ont') and isinstance(files, list)]
        self.input_data = saved.get("facts", {})
        self.private_reads = private_reads(saved, request.get("groups"))
        write_json(self.report / "inputs.json", public_inputs(saved,self.private_reads))
        self.manifest = {"schema_version": SCHEMA, "run_id": run_id,
                         "started_at": now(), "ended_at": None, "status": "running",
                         "workspace_name": root.name, "workspace_layout": layout_descriptor(self.layout), "steps": [], "errors": [],
                         "execution_resources": read_resources(root)}
        self.manifest["trusted_prefix"] = trust_prefix
        self.records = {}
        self.output_tails = {}
        self.cached_stages_by_unit = {}
        self.current_unit_id = None
        for index, unit in enumerate(units, 1):
            filename = f"steps/{index:03d}.json"
            record = step_record(run_id, unit.unit_id, order=index, status="pending",
                                 command=unit.command_relpath, execution="not_started", history=[])
            if self.layout.path("metadata/backbone_entry.json").is_file():
                labels = {"backbone_q0":"初始骨架 / Input backbone", "backbone_baseline":"输入骨架交接 / Direct backbone handoff", "backbone_comparison":"骨架比较 / Backbone comparison"}
                if unit.unit_id.startswith("q0_chr:"): record["title"] = "染色体展示比对 / Display alignments: " + unit.unit_id.split(":",1)[1]
                elif unit.unit_id in labels: record["title"] = labels[unit.unit_id]
            if not trust_prefix:
                record["command_text"] = local_path(root, unit.command_relpath).read_text(encoding="utf-8")
            self.records[unit.unit_id] = (filename, record)
            self.manifest["steps"].append(filename)
            write_json(self.report / filename, hide_paths(record,self.private_reads))
        if units and all(unit.unit_id in POST_LGZ_ONLY_UNITS for unit in units):
            self._carry_verified_lgz_for_downstream_only()
        self.manifest.update(self.snapshot_extensions())
        self.save()
        render(self.report)

    def save(self):
        write_json(self.report / "manifest.json", hide_paths(self.manifest,self.private_reads))

    def _prior_report_candidates(self) -> list[Path]:
        if self._prior_candidates is not None:
            return self._prior_candidates
        candidates: list[Path] = []
        seen: set[Path] = set()
        root_resolved = self.root.resolve()
        if self.previous_report and not self.previous_report.is_symlink() and self.previous_report.is_dir():
            resolved = self.previous_report.resolve()
            if resolved.is_relative_to(root_resolved):
                candidates.append(self.previous_report)
                seen.add(resolved)
        history_dir = workspace_join(self.root, ".report_history")
        if not history_dir.is_symlink() and history_dir.is_dir():
            ranked: list[tuple[str, str, Path]] = []
            for entry in history_dir.iterdir():
                if entry.is_symlink() or not entry.is_dir():
                    continue
                resolved = entry.resolve()
                if resolved in seen or not resolved.is_relative_to(root_resolved):
                    continue
                manifest = read_json(entry / "manifest.json", {})
                if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA or not manifest.get("run_id"):
                    continue
                stamp = str(manifest.get("ended_at") or manifest.get("started_at") or "")
                ranked.append((stamp, entry.name, entry))
                seen.add(resolved)
            ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
            candidates.extend(entry for _, _, entry in ranked)
        self._prior_candidates = candidates
        return candidates

    def _find_verified_lgz_report(self) -> tuple[Path | None, str | None, dict | None]:
        if self._verified_lgz_source is not None:
            return self._verified_lgz_source
        fallback: tuple[Path | None, str | None, dict | None] = (None, None, None)
        for source in self._prior_report_candidates():
            snapshot = _extract_final_snapshot(source)
            if not snapshot or not lgz_snapshot_matches_workspace(self.root, snapshot, layout=self.layout):
                continue
            run_id = snapshot["run_id"]
            has_stages = any((source / "steps").glob("grt-*.json"))
            if has_stages:
                self._verified_lgz_source = (source, run_id, snapshot)
                return self._verified_lgz_source
            if fallback[0] is None:
                fallback = (source, run_id, snapshot)
        self._verified_lgz_source = fallback
        return fallback

    def _carry_verified_lgz_for_downstream_only(self) -> None:
        source, src_run, snapshot = self._find_verified_lgz_report()
        if not source or not src_run or not snapshot:
            return
        write_json(self.report / "final_snapshot.json", {
            **snapshot,
            "run_id": self.run_id,
            "facts_source_run_id": snapshot.get("facts_source_run_id", src_run),
        })
        for unit_id in ("grt_step1", "grt_step2", "grt_step12", "grt_step3"):
            self._reuse_lgz_substages(unit_id, src_run, source)

    def _prepare_facts_match_checkpoint(self, facts: dict) -> bool:
        cp_path = self.layout.path("grt/checkpoints/donor_freeze.json")
        if cp_path.is_symlink() or not cp_path.is_file():
            return True
        cp = read_json(cp_path, {})
        if not isinstance(cp, dict) or cp.get("status") not in (None, "success"):
            return False
        hashes = cp.get("output_hashes") or {}
        q0_rel = self.layout.relative("grt/q/q0.fa")
        expected = hashes.get(q0_rel, hashes.get("grt/q/q0.fa"))
        q0_sha = ((facts.get("sequence_versions") or {}).get("q0") or {}).get("sha256")
        if expected and q0_sha and q0_sha != expected:
            return False
        return True

    def _reuse_lgz_substages(self, unit_id, prior_run=None, source_report=None):
        # A fast hit or upstream-of-breakpoint skip starts no LGZ child to republish
        # these per-stage snapshots. Carry only checkpoint-bound facts.
        stages = {"grt_step1": ("step1",), "grt_step2": ("step2",),
                  "grt_step12": ("step1", "step2"), "grt_step3": ("step3",)}.get(unit_id, ())
        if not stages:
            return
        sources: list[tuple[Path, str | None]] = []
        seen: set[Path] = set()
        if source_report and source_report.is_dir():
            sources.append((source_report, prior_run))
            seen.add(source_report.resolve())
        for candidate in self._prior_report_candidates():
            resolved = candidate.resolve()
            if resolved not in seen:
                sources.append((candidate, None))
                seen.add(resolved)
        for stage in stages:
            rel = f"steps/grt-{stage}.json"
            cp = read_json(self.layout.path(f"grt/checkpoints/{stage}.json"), {})
            q_name = {"step1": "q1", "step2": "q2", "step3": "q3"}[stage]
            q_path = f"grt/q/{q_name}.fa"
            hashes = cp.get("output_hashes", {})
            expected_q = hashes.get(self.layout.relative(q_path), hashes.get(q_path))
            for src, expected_run in sources:
                manifest = read_json(src / "manifest.json", {})
                run = expected_run or (manifest.get("run_id") if isinstance(manifest, dict) else None)
                if not run:
                    continue
                old = read_json(src / rel, {})
                if (old.get("schema_version"), old.get("run_id"), old.get("stage_id"), old.get("parent_unit"),
                    old.get("status")) != (SCHEMA, run, stage, unit_id, "success"):
                    continue
                result = old.get("facts", {}).get("result", {})
                if (not result.get("input_fingerprint") or result["input_fingerprint"] != cp.get("input_fingerprint")
                        or not result.get("q_output_sha256") or result["q_output_sha256"] != expected_q):
                    continue
                write_json(self.report / rel, {**old, "run_id": self.run_id, "execution": "cache_reused",
                           "facts_source_run_id": old.get("facts_source_run_id", run)})
                break

    def _carry_prior_unit(self, unit_id: str, filename: str, record: dict, *, strict_workspace_check: bool) -> None:
        # Fast-path SKIP_VALID on the immediate previous report preserves existing behavior.
        if not strict_workspace_check and self.previous_report:
            prior = read_json(self.previous_report / filename, {})
            if prior.get("stage_id") == unit_id and prior.get("status") == "success" and isinstance(prior.get("facts"), dict):
                record.update(facts=prior["facts"], facts_source_run_id=prior.get("facts_source_run_id", prior["run_id"]))
                self._reuse_lgz_substages(unit_id, prior["run_id"], self.previous_report)
                if unit_id in LGZ_FINAL_SNAPSHOT_UNITS:
                    snapshot = _extract_final_snapshot(self.previous_report, prior["run_id"])
                    if snapshot:
                        write_json(self.report / "final_snapshot.json", {
                            **snapshot,
                            "run_id": self.run_id,
                            "facts_source_run_id": snapshot.get("facts_source_run_id", prior["run_id"]),
                        })
                        return
                else:
                    return

        verified_source, verified_run, verified_snapshot = self._find_verified_lgz_report()
        search_order: list[Path] = []
        seen: set[Path] = set()
        if verified_source is not None:
            search_order.append(verified_source)
            seen.add(verified_source.resolve())
        for candidate in self._prior_report_candidates():
            resolved = candidate.resolve()
            if resolved not in seen:
                search_order.append(candidate)
                seen.add(resolved)

        matched_source: Path | None = None
        matched_run: str | None = None
        for source in search_order:
            prior, prior_run = _find_unit_in_report(source, unit_id, filename)
            if not prior or not prior_run:
                continue
            if unit_id in LGZ_PREPARE_IDS or unit_id == "backbone_q0":
                if not self._prepare_facts_match_checkpoint(prior["facts"]):
                    continue
            record.update(facts=prior["facts"], facts_source_run_id=prior.get("facts_source_run_id", prior_run))
            matched_source, matched_run = source, prior_run
            break

        self._reuse_lgz_substages(unit_id, matched_run, matched_source)

        if unit_id in LGZ_FINAL_SNAPSHOT_UNITS:
            if verified_snapshot and verified_run:
                write_json(self.report / "final_snapshot.json", {
                    **verified_snapshot,
                    "run_id": self.run_id,
                    "facts_source_run_id": verified_snapshot.get("facts_source_run_id", verified_run),
                })
            elif strict_workspace_check and has_committed_lgz_completion(self.root, layout=self.layout):
                write_json(self.report / "final_snapshot.json", {
                    "schema_version": SCHEMA,
                    "run_id": self.run_id,
                    **capture_final(self.root),
                })

    def event(self, event: str, unit, message: str, row: dict | None):
        if unit is None:
            if event == "SUCCESS":
                self.manifest["status"] = "success"
            elif event == "INTERRUPTED":
                self.manifest["status"] = "interrupted"
            self.save()
            return
        filename, record = self.records[unit.unit_id]
        record["history"].append({"at": now(), "event": event, "message": message})
        record["recorded_at"] = now()
        if row:
            record["runtime"] = dict(row)
            record["status"] = row["state"]
        if event == "START":
            self.current_unit_id = unit.unit_id
            self.output_tails[unit.unit_id] = deque(maxlen=80)
            self.cached_stages_by_unit[unit.unit_id] = set()
            record["execution"] = "computed"
            script = local_path(self.root, unit.command_relpath)
            record["command_text"] = script.read_text(encoding="utf-8")
        if event in {"CACHE_HIT", "SKIP_VALID"}:
            record["execution"] = "cache_reused"
        if event == "SKIP_MIGRATED_LGZ":
            record["execution"] = "frozen_original_lgz"
        if event == "SKIP_BREAKPOINT":
            record.update(execution="not_run", not_executed_reason="upstream_of_breakpoint")
            self._carry_prior_unit(unit.unit_id, filename, record, strict_workspace_check=True)
            if (
                unit.unit_id == "assign"
                and "facts" not in record
                and self.layout.path("metadata/chr_assignments.tsv").is_file()
            ):
                record["facts"] = project_report_facts(collect_unit(self.root, unit.unit_id, self.input_data))
                record.setdefault("facts_source_run_id", self.run_id)
        elif event == "SKIP_VALID" and self.trust_prefix:
            # Never re-scan the input FASTA/PAF just for a cache-hit report.
            self._carry_prior_unit(unit.unit_id, filename, record, strict_workspace_check=False)
            if (
                unit.unit_id == "assign"
                and "facts" not in record
                and self.layout.path("metadata/chr_assignments.tsv").is_file()
            ):
                record["facts"] = project_report_facts(collect_unit(self.root, unit.unit_id, self.input_data))
                record.setdefault("facts_source_run_id", self.run_id)
        elif event in {"SUCCESS", "SKIP_VALID", "SKIP_MIGRATED_LGZ"}:
            record["facts"] = project_report_facts(collect_unit(self.root, unit.unit_id, self.input_data))
            for path in (self.report / "steps").glob("grt-*.json"):
                substage = read_json(path)
                if substage.get("parent_unit") == unit.unit_id:
                    cached = self.cached_stages_by_unit.get(unit.unit_id, set())
                    substage["execution"] = ("frozen_original_lgz" if event == "SKIP_MIGRATED_LGZ" else
                                             "cache_reused" if substage["stage_id"] in cached else "computed")
                    write_json(path, substage)
            if unit.unit_id in ("grt_step3", "backbone_baseline"):
                write_json(self.report / "final_snapshot.json", {
                    "schema_version": SCHEMA, "run_id": self.run_id,
                    **capture_final(self.root)})
        if event in {"FAILED", "INTERRUPTED"}:
            self.manifest["status"] = event.lower()
            record["failure_reason"] = hide_paths(message,self.private_reads)
        if event in {"SUCCESS", "FAILED", "INTERRUPTED"}:
            record["output_tail"] = list(self.output_tails.get(unit.unit_id, ()))
        write_json(self.report / filename, hide_paths(record,self.private_reads))
        self.save()
        if event in {"SUCCESS", "SKIP_VALID", "SKIP_MIGRATED_LGZ", "FAILED", "INTERRUPTED"}:
            self.refresh()

    def child_output(self, line: str, unit_id: str | None = None):
        unit_id = unit_id or self.current_unit_id
        self.output_tails.setdefault(unit_id, deque(maxlen=80)).append(line[:4000])
        parts = line.split()
        if len(parts) >= 4 and parts[0] in {"LGZ", "GRT"} and parts[2:4] == ["cache", "hit:"]:
            self.cached_stages_by_unit.setdefault(unit_id, set()).add(parts[1])

    def snapshot_extensions(self):
        timing = timing_summary(self.layout, (r for _,r in self.records.values()))
        extra = {}
        cfg = ledger = None
        if self.layout.path("metadata/backbone_entry.json").is_file():
            from backbone_entry import entry
            cfg = entry(self.root)
            extra = {"backbone_entry":cfg, "backbone_mode":cfg["backbone_mode"], "reference_mode":cfg["reference_mode"]}
            ledger = stages(cfg, timing, self.manifest["status"])
            completion = self.layout.path(f".runtime/refinement/completions/{self.run_id}.json")
            if completion.is_file():
                done = read_json(completion)
                batch = self.layout.path(f".runtime/refinement/batches/{done['batch_id']}.json")
                if batch.is_file() and digest(batch) == done.get("batch_sha256"):
                    refinement_stage(ledger, read_json(batch))
            extra["backbone_stages"] = {"run_id":self.run_id, **ledger}
            write_json(self.layout.path(".run_all/backbone_stages.json"),extra["backbone_stages"])
            comparison = self.layout.path("metadata/backbone_comparison.json")
            if comparison.is_file(): extra["backbone_comparison"] = read_json(comparison)
        if ledger is None:
            ledger = stages({}, timing, self.manifest["status"])
        extra["entry_overview"] = run_overview(self.input_data["entry_overview"], cfg,
                                               extra.get("backbone_comparison"), ledger, None if self.trust_prefix else self.layout)
        return {**extra,"workspace_layout": layout_descriptor(self.layout),
                      "stage_timing_summary": timing,
                      "delivery_summary": {"boundary": "before_archive_commit", "workspace_paths": {
                          "lgz_report": self.layout.relative("report"),
                          "final_directory": "05_final" if self.layout.version == 2 else None,
                          "delivery_directory": "07_delivery" if self.layout.version == 2 else None,
                          "results_catalog": "05_final/results.tsv" if self.layout.result_prefix else None}, "outputs": [o
                         for unit, (_, r) in self.records.items() if unit.startswith("package_")
                         for o in r.get("facts", {}).get("outputs", [])]}}
    def refresh(self):
        extensions = self.snapshot_extensions()
        self.manifest.update(extensions)
        self.save()
        write_json(self.report / "final_summary.json", {**final_summary(self.root, self.report), **extensions})
        render(self.report)

    def finish(self, error: str | None = None):
        if error:
            self.manifest["errors"].append(error)
            self.manifest["status"] = "failed"
            for filename, record in self.records.values():
                if record["status"] == "running":
                    record["status"] = "failed"
                    record["history"].append({"at": now(), "event": "FAILED", "message": error})
                    write_json(self.report / filename, hide_paths(record,self.private_reads))
        elif self.manifest["status"] == "running":
            self.manifest["status"] = "interrupted"
        self.manifest["ended_at"] = now()
        for filename, record in self.records.values():
            if record["status"] == "pending":
                record["not_executed_reason"] = "pipeline_stopped_before_this_stage"
                write_json(self.report / filename, hide_paths(record,self.private_reads))
        self.save()
        self.refresh()
        # Older releases wrote report sidecars beside the App delivery archives.
        # The report now ships inside both delivery archives, so remove stale
        # sidecars to leave only the two user-facing ZIPs.
        for suffix in (".report.html", ".report.zip"):
            (self.root.parent / f"{self.root.name}{suffix}").unlink(missing_ok=True)

    def delivery_failure(self, error: str):
        self.manifest["status"] = "failed"
        self.manifest["errors"].append(error)
        self.manifest["ended_at"] = now()
        self.save()
        self.refresh()


def _final_report_files(root: Path) -> tuple[Path, list[Path], tuple[Path, ...]]:
    report = workspace_join(root, "report")
    required = (report / "manifest.json", report / "report.html", report / "render_report.py")
    missing = next((path for path in required if not path.is_file()), None)
    if missing is not None:
        raise ValueError(f"final report artifact is missing: {missing}")
    files = [
        path for path in sorted(report.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    ]
    return report, files, required


def _stage_final_report(root: Path, staging: Path, report: Path, report_files: list[Path]) -> None:
    if staging.name != root.name or not staging.is_dir():
        raise ValueError(f"delivery staging directory is invalid: {staging}")
    target = staging / "report"
    if target.exists():
        raise ValueError(f"delivery staging already contains a report: {staging}")
    target.mkdir(parents=True)
    for path in report_files:
        destination = target / path.relative_to(report)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)


def _archive_stamp(path):
    st = path.lstat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@dataclass(frozen=True)
class _CheckedArchive:
    stamp: tuple
    sha256: str

    def before_publish(self, path):
        if _archive_stamp(path) != self.stamp:
            raise ValueError(f"delivery archive changed after validation: {path}")

    def receipt(self, path):
        # Renaming legitimately changes ctime, not the file we just validated.
        if _archive_stamp(path)[:-1] != self.stamp[:-1]:
            raise ValueError(f"published delivery differs from validated archive: {path}")
        return {"file": path.name, "path": str(path), "size_bytes": self.stamp[2], "sha256": self.sha256}


def _validate_delivery_archive(path: Path, required_members: set[str], format_name: str, compressor_sha=None) -> _CheckedArchive:
    stamp = _archive_stamp(path)
    if not strict_verify():
        validate_frame(path, format_name)
        sha = compressor_sha if compressor_sha is not None else digest(path)
    elif format_name == "tar.gz":
        sha = validate_tar_archive(path, required_members)
    else:
        # ZIP validation seeks between members: its reads are not in file order.
        with zipfile.ZipFile(path) as archive:
            corrupt = archive.testzip()
            if corrupt is not None:
                raise ValueError(f"delivery archive contains a corrupt member: {corrupt}")
            missing = required_members.difference(archive.namelist())
            if missing:
                raise ValueError(f"delivery archive is missing embedded report members: {missing}")
        sha = digest(path)
    proof = _CheckedArchive(stamp, sha)
    proof.before_publish(path)
    return proof


def finalize_delivery_archives_from_staging(
    root: Path, deliveries: list[tuple[Path, Path]],
) -> list[dict[str, object]]:
    """Build complete delivery archives once, then publish all of them atomically."""
    root = root.resolve()
    from workspace_layout import WorkspaceLayout
    if WorkspaceLayout.detect(root).project_delivery:
        raise ValueError("Single-mode publication is not supported for project deliveries; use the prepared package helper or run_all.sh")
    report, report_files, required = _final_report_files(root)
    format_name, threads = archive_options(root)
    prefix = f"{root.name}/report/"
    required_members = {prefix + path.relative_to(report).as_posix() for path in required}
    prepared: list[tuple[Path, Path, _CheckedArchive]] = []
    backups: list[tuple[Path, Path | None]] = []
    staged_reports: list[Path] = []
    artifacts: list[dict[str, object]] = []
    swap_complete = False
    try:
        for archive_path, staging in deliveries:
            archive_path = archive_path.resolve()
            staging = staging.resolve()
            _stage_final_report(root, staging, report, report_files)
            staged_reports.append(staging / "report")
            temporary = archive_path.with_name(
                f".{archive_path.name}.complete.{uuid.uuid4().hex}.tmp"
            )
            try:
                print(
                    f"Compressing {format_name}: "
                    f"threads={threads if format_name == 'tar.gz' else 1}",
                    flush=True,
                )
                sha = create_archive(staging, temporary, format_name, threads)
                proof = _validate_delivery_archive(temporary, required_members, format_name, sha)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
            prepared.append((archive_path, temporary, proof))

        for archive_path, temporary, proof in prepared:
            proof.before_publish(temporary)
            backup = None
            if archive_path.exists():
                backup = archive_path.with_name(
                    f".{archive_path.name}.before-complete.{uuid.uuid4().hex}.bak"
                )
                os.replace(archive_path, backup)
            backups.append((archive_path, backup))
            os.replace(temporary, archive_path)
        artifacts = [proof.receipt(path) for path, _, proof in prepared]
        swap_complete = True
    except Exception:
        for archive_path, backup in reversed(backups):
            archive_path.unlink(missing_ok=True)
            if backup is not None and backup.exists():
                os.replace(backup, archive_path)
        raise
    finally:
        for _, temporary, _ in prepared:
            temporary.unlink(missing_ok=True)
        for staged_report in staged_reports:
            shutil.rmtree(staged_report, ignore_errors=True)
        if swap_complete:
            for _, backup in backups:
                if backup is not None:
                    backup.unlink(missing_ok=True)
            staging_roots = set()
            for _, staging in deliveries:
                shutil.rmtree(staging.parent, ignore_errors=True)
                staging_roots.add(staging.parent.parent)
            for staging_root in staging_roots:
                with contextlib.suppress(OSError):
                    staging_root.rmdir()
    return artifacts


def embed_report_in_delivery_archives(root: Path, archives: list[Path]) -> list[dict[str, object]]:
    """Atomically attach the finalized report directory to delivery archives."""
    from workspace_layout import WorkspaceLayout
    if WorkspaceLayout.detect(root).project_delivery:
        raise ValueError("project archives may be changed only by the paired-generation publisher")
    root = root.resolve()
    report, report_files, required = _final_report_files(root)
    prefix = f"{root.name}/report/"
    required_members = {prefix + path.relative_to(report).as_posix() for path in required}
    prepared: list[tuple[Path, Path, _CheckedArchive]] = []
    backups: list[tuple[Path, Path]] = []
    artifacts: list[dict[str, object]] = []
    swap_complete = False
    try:
        for archive_path in archives:
            archive_path = archive_path.resolve()
            if not archive_path.is_file():
                raise FileNotFoundError(f"delivery archive is missing: {archive_path}")
            temporary = archive_path.with_name(
                f".{archive_path.name}.with-report.{uuid.uuid4().hex}.tmp"
            )
            try:
                if archive_path.name.endswith(".tar.gz"):
                    _, threads = archive_options(root)
                    compressor_sha = attach_tar_report(archive_path, temporary, root, report_files, threads)
                else:
                    compressor_sha = None  # ZIP seeks while appending; hash the final bytes once.
                    shutil.copyfile(archive_path, temporary)
                    with zipfile.ZipFile(temporary, "a", compression=zipfile.ZIP_DEFLATED) as archive:
                        if any(name.startswith(prefix) for name in archive.namelist()):
                            raise ValueError(f"delivery archive already contains a report: {archive_path}")
                        for path in report_files:
                            relative = path.relative_to(report).as_posix()
                            archive.write(path, prefix + relative)
                proof = _validate_delivery_archive(temporary, required_members,
                                                   "tar.gz" if archive_path.name.endswith(".tar.gz") else "zip", compressor_sha)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
            prepared.append((archive_path, temporary, proof))

        for archive_path, temporary, proof in prepared:
            proof.before_publish(temporary)
            backup = archive_path.with_name(
                f".{archive_path.name}.before-report.{uuid.uuid4().hex}.bak"
            )
            os.replace(archive_path, backup)
            backups.append((archive_path, backup))
            os.replace(temporary, archive_path)
        artifacts = [proof.receipt(path) for path, _, proof in prepared]
        swap_complete = True
    except Exception:
        for archive_path, backup in reversed(backups):
            if backup.exists():
                archive_path.unlink(missing_ok=True)
                os.replace(backup, archive_path)
        raise
    finally:
        for _, temporary, _ in prepared:
            temporary.unlink(missing_ok=True)
        if swap_complete:
            for _, backup in backups:
                backup.unlink(missing_ok=True)

    return artifacts


def prepare_start(root: Path, argv: list[str]):
    report = fresh_directory(root)
    run_id = "prepare-" + uuid.uuid4().hex
    sources = []
    for index, value in enumerate(argv):
        if value in {"--hifi", "--ont"}:
            originals = []
            for candidate in argv[index + 1:]:
                if candidate.startswith("-"):
                    break
                originals.append((value[2:], candidate))
        elif value in {"--backbone", "-b"} and index + 1 < len(argv):
            originals = [("Input backbone", argv[index + 1])]
        elif ("-b" in argv or "--backbone" in argv) and value in {"--ref", "--ds"} and index+1 < len(argv):
            named = index+2 < len(argv) and not argv[index+2].startswith("-")
            originals = [(argv[index+1] if named else Path(argv[index+1]).name, argv[index+2 if named else index+1])]
        elif value in {"--ref", "--ds"} and index + 2 < len(argv):
            originals = [tuple(argv[index + 1:index + 3])]
        elif value in {"--reads", "--cen"} and index + 1 < len(argv):
            originals = [(value[2:], argv[index + 1])]
        else:
            continue
        for name, original in originals:
            path = Path(original).resolve()
            sources.append({"option": value, "name": name, "original_path": str(path),
                            "size_bytes": path.stat().st_size if path.is_file() else None,
                            "mtime_ns": path.stat().st_mtime_ns if path.is_file() else None,
                            "sha256": None, "identity_note": "原始文件记录路径、大小和修改时间；规范化 FASTA 另记 SHA-256。"})
    data = {"schema_version": SCHEMA, "run_id": run_id, "started_at": now(),
            "status": "running", "argv": argv, "sources": sources, "facts": {}}
    write_json(report / "inputs.json", public_inputs(data, private_reads(data)))
    # Invalidate old preparation provenance immediately, including on failure.
    write_json(workspace_join(root, "metadata/report_inputs.json"), data)
    write_json(report / "manifest.json", {"schema_version": SCHEMA, "run_id": run_id,
               "workspace_name": root.name, "workspace_layout": layout_descriptor(WorkspaceLayout.detect(root)), "status": "preparing", "started_at": data["started_at"],
               "ended_at": None, "steps": [], "errors": []})
    render(report)


def prepare_finish(root: Path, exit_code: int):
    report = workspace_join(root, "report")
    data = read_json(workspace_join(root, "metadata/report_inputs.json"))
    if data is None:
        raise ValueError("preparation report was not initialized")
    data.update(status="success" if exit_code == 0 else "failed", ended_at=now(), exit_code=exit_code)
    if exit_code == 0:
        data["facts"] = inputs(root)
    else:
        data["notes"] = ["输入准备未完成；没有把残留文件当成本次成功输出。详见 prepare 的终端错误。"]
    write_json(report / "inputs.json", public_inputs(data, private_reads(data)))
    write_json(workspace_join(root, "metadata/report_inputs.json"), data)
    manifest = read_json(report / "manifest.json")
    manifest.update(status="prepared" if exit_code == 0 else "failed", ended_at=now())
    write_json(report / "manifest.json", manifest)
    render(report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=[
            "prepare-start", "prepare-finish", "embed-delivery-report", "finalize-delivery"
        ]
    )
    parser.add_argument("--server-dir", type=Path, required=True)
    parser.add_argument("--exit-code", type=int, default=0)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--kind", choices=["full", "light"])
    # Preserve the exact prepare argv without interpreting its option names.
    raw = sys.argv[1:]
    split = raw.index("--") if "--" in raw else len(raw)
    args = parser.parse_args(raw[:split])
    root = args.server_dir.resolve()
    if args.action == "prepare-start":
        prepare_start(root, raw[split + 1:])
    elif args.action == "prepare-finish":
        prepare_finish(root, args.exit_code)
    elif args.action == "embed-delivery-report":
        if args.archive is None:
            parser.error("embed-delivery-report requires --archive")
        embed_report_in_delivery_archives(root, [args.archive])
    else:
        if args.kind is None:
            parser.error("finalize-delivery requires --kind")
        from delivery_archive import delivery_path, delivery_staging_path
        finalize_delivery_archives_from_staging(
            root, [(delivery_path(root, args.kind), delivery_staging_path(root, args.kind))]
        )



# Compatibility aliases for existing Python consumers.
record_grt_result = record_lgz_result

if __name__ == "__main__":
    main()
