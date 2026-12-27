from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from ..run_resources import execution_threads

try:
    from project_minimap import mapping_flags
except ModuleNotFoundError:
    from ..project_minimap import mapping_flags

from dataclasses import dataclass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
try:
    from minimap2_diagnostics import cigar_assertion_hint, log_tail
except ModuleNotFoundError:  # Imported through server.tools.
    from ..minimap2_diagnostics import cigar_assertion_hint, log_tail
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Iterable

from .common import *
from .stage_schema import *
from .stage_io import *
from .stage_alignment import *
from .stage_replay import *

try:
    from runtime_verification import (
        read_stage_stamps,
        stat_stamp_matches,
        trust_upstream,
        verify_sealed_file,
        write_stage_stamps,
    )
except ModuleNotFoundError:
    from ..runtime_verification import (
        read_stage_stamps,
        stat_stamp_matches,
        trust_upstream,
        verify_sealed_file,
        write_stage_stamps,
    )


def fasta_bytes(records: Iterable[tuple[str, str]]) -> bytes:
    payload = bytearray()
    for name, sequence in records:
        payload.extend(f">{name}\n".encode("utf-8"))
        for start in range(0, len(sequence), 80):
            payload.extend((sequence[start : start + 80] + "\n").encode("utf-8"))
    return bytes(payload)

def checkpoint_result(
    server_dir: Path,
    stage: str,
    fingerprint: str,
) -> dict[str, object] | None:
    checkpoint_path = workspace_join(server_dir, f"grt/checkpoints/{stage}.json")
    if not checkpoint_path.is_file():
        return None
    try:
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if checkpoint.get("workflow") != WORKFLOW or checkpoint.get("stage") != stage:
            return None
        if checkpoint.get("status") != "success" or checkpoint.get("input_fingerprint") != fingerprint:
            return None
        output_hashes = checkpoint.get("output_hashes")
        if not isinstance(output_hashes, dict) or not output_hashes:
            return None
        output_stamps = checkpoint.get("output_stamps") or read_stage_stamps(
            server_dir, stage, checkpoint_path, hasher=sha256_file
        )
        for relpath, expected_hash in output_hashes.items():
            path = workspace_join(server_dir, relpath)
            stamp = output_stamps.get(relpath)
            if not path.is_file():
                return None
            if trust_upstream():
                if stamp is not None and not stat_stamp_matches(path, stamp):
                    if sha256_file(path) != expected_hash:
                        return None
            elif not verify_sealed_file(path, expected_hash, stamp=stamp, check_header=True, hasher=sha256_file):
                return None
        result_path = workspace_join(server_dir, str(checkpoint["result_relpath"]))
        result = load_result_manifest(server_dir, result_path, checkpoint)
        if result.get("stage") != stage or result.get("input_fingerprint") != fingerprint:
            return None
        return result
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def completed_stage_result(server_dir: Path, stage: str, *, consumed_outputs=None, source_authorization=None) -> dict[str, object]:
    """Load one completed stage without recomputing its producer fingerprint."""
    checkpoint_path = workspace_join(server_dir, f"grt/checkpoints/{stage}.json")
    try:
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if not isinstance(checkpoint, dict):
            fail(f"{stage} checkpoint must be an object")
        if (
            checkpoint.get("workflow") != WORKFLOW
            or checkpoint.get("stage") != stage
            or checkpoint.get("status") != "success"
        ):
            fail(f"{stage} checkpoint identity is invalid")
        output_hashes = checkpoint.get("output_hashes")
        if not isinstance(output_hashes, dict) or not output_hashes:
            fail(f"{stage} checkpoint has no validated outputs")
        if source_authorization is not None and checkpoint["fingerprint_payload"]["source_authorization"] != source_authorization:
            fail(f"{stage} checkpoint belongs to a different frozen source authorization")
        result_path = workspace_join(server_dir, str(checkpoint["result_relpath"]))
        if consumed_outputs is None:
            required = output_hashes.items()
        else:
            # The result carries the source rows and accepted intervals. Other
            # files (PAF, logs, diagnostics) belong to the producer's full audit.
            logical_result = f"grt/evidence/{stage}/result.json"
            if result_path != workspace_join(server_dir, logical_result):
                fail(f"{stage} checkpoint points to an unexpected result")
            required = []
            for rel in (logical_result, *consumed_outputs):
                physical = workspace_join(server_dir, rel).relative_to(server_dir).as_posix()
                required.append((rel, output_hashes.get(rel, output_hashes.get(physical))))
        output_stamps = checkpoint.get("output_stamps") or read_stage_stamps(
            server_dir, stage, checkpoint_path, hasher=sha256_file
        )
        for relpath, expected_hash in required:
            path = workspace_join(server_dir, str(relpath))
            physical = path.relative_to(server_dir).as_posix() if path.is_relative_to(server_dir) else str(relpath)
            stamp = output_stamps.get(str(relpath), output_stamps.get(physical))
            if not expected_hash or not path.is_file():
                fail(f"{stage} checkpoint output is missing or changed: {relpath}")
            if trust_upstream():
                if stamp is not None and not stat_stamp_matches(path, stamp):
                    if sha256_file(path) != expected_hash:
                        fail(f"{stage} checkpoint output is missing or changed: {relpath}")
            elif not verify_sealed_file(path, expected_hash, stamp=stamp, check_header=True, hasher=sha256_file):
                fail(f"{stage} checkpoint output is missing or changed: {relpath}")
        result = load_result_manifest(server_dir, result_path, checkpoint)
        if not isinstance(result, dict):
            fail(f"{stage} result must be an object")
        if (
            result.get("stage") != stage
            or result.get("input_fingerprint") != checkpoint.get("input_fingerprint")
        ):
            fail(f"{stage} result identity differs from its checkpoint")
        return result
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        fail(f"cannot load completed {stage} result: {exc}")

def commit_stage_directory(temporary: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        shutil.rmtree(destination)
    os.replace(temporary, destination)

def invalidate_step12_from(server_dir: Path, stage: str) -> None:
    order = ["step1", "step2"]
    outputs = {"step1": "q1", "step2": "q2"}
    start = order.index(stage)
    for invalid_stage in order[start:]:
        (workspace_join(server_dir, f"grt/checkpoints/{invalid_stage}.json")).unlink(missing_ok=True)
        (workspace_join(server_dir, f"grt/checkpoints/{invalid_stage}.stamps.json")).unlink(missing_ok=True)
        (workspace_join(server_dir, f"grt/q/{outputs[invalid_stage]}.fa")).unlink(missing_ok=True)
        artifact = workspace_join(server_dir, f"grt/evidence/{invalid_stage}")
        if artifact.is_dir():
            shutil.rmtree(artifact)
    invalidate_step3(server_dir)


def invalidate_step3(server_dir: Path) -> None:
    for stage in ("step3", "finalize"):
        (workspace_join(server_dir, f"grt/checkpoints/{stage}.json")).unlink(missing_ok=True)
        (workspace_join(server_dir, f"grt/checkpoints/{stage}.stamps.json")).unlink(missing_ok=True)
    (workspace_join(server_dir, "grt/q/q3.fa")).unlink(missing_ok=True)
    (workspace_join(server_dir, "metadata/grt_final_path.json")).unlink(missing_ok=True)
    artifact = workspace_join(server_dir, "grt/evidence/step3")
    if artifact.is_dir():
        shutil.rmtree(artifact)

def write_checkpoint(
    server_dir: Path,
    stage: str,
    fingerprint: str,
    fingerprint_payload: dict[str, object],
    result_relpath: str,
    output_relpaths: list[str],
    *,
    precomputed_hashes: dict[str, str] | None = None,
) -> Path:
    checkpoint_path = workspace_join(server_dir, f"grt/checkpoints/{stage}.json")
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    known = precomputed_hashes or {}
    output_hashes: dict[str, str] = {}
    sorted_relpaths = sorted(output_relpaths)
    for relpath in sorted_relpaths:
        path = workspace_join(server_dir, relpath)
        output_hashes[relpath] = known[relpath] if relpath in known else sha256_file(path)
    checkpoint = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": stage,
        "status": "success",
        "input_fingerprint": fingerprint,
        "fingerprint_payload": fingerprint_payload,
        "result_relpath": result_relpath,
        "output_hashes": output_hashes,
    }
    temporary = checkpoint_path.with_name(f".{checkpoint_path.name}.tmp.{os.getpid()}")
    temporary.write_text(
        json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="",
    )
    os.replace(temporary, checkpoint_path)
    write_stage_stamps(server_dir, stage, checkpoint_path, sorted_relpaths, hasher=sha256_file)
    return checkpoint_path

def run_minimap(
    executable: str,
    threads: int,
    donor_fasta: Path,
    flank_fasta: Path,
    paf_path: Path,
    stage_dir: Path,
    *,
    keep_all_chains: bool = False,
    seed_flags=(),
) -> None:
    command = [
        executable,
        "-x",
        PRESET,
        *seed_flags,
        "-t",
        str(execution_threads(threads)),
        "-c",
        *(["-P"] if keep_all_chains else []),
        "-o",
        str(paf_path),
        str(donor_fasta),
        str(flank_fasta),
    ]
    (stage_dir / "command.txt").write_text(shlex.join(command) + "\n", encoding="utf-8", newline="")
    with (stage_dir / "stdout.log").open("w", encoding="utf-8", newline="") as stdout_handle, (
        stage_dir / "stderr.log"
    ).open("w", encoding="utf-8", newline="") as stderr_handle:
        completed = subprocess.run(command, stdout=stdout_handle, stderr=stderr_handle, check=False)
    if completed.returncode != 0:
        fail(
            f"minimap2 failed for {stage_dir.name} with exit code {completed.returncode}; "
            f"command={stage_dir / 'command.txt'}, stderr={stage_dir / 'stderr.log'}"
            + ("; " + hint if (hint := cigar_assertion_hint(log_tail(stage_dir / "stderr.log"))) else "")
        )
    if not paf_path.is_file():
        fail(f"minimap2 did not create the expected PAF: {paf_path}")

@dataclass(frozen=True)
class ChromosomeAlignmentPlan:
    directory: Path
    payload: dict
    hit: bool


def plan_chromosome_alignment(server_dir, stage, chromosome, q_input_sha256, q_chromosome_sha256,
                              q_segment_rows, flank_records, query_map, donor_set, target_lengths,
                              minimap, parameters, cache_scope):
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": stage,
        "chr": chromosome,
        "q_source_sha256": q_input_sha256,
        "q_chromosome_sha256": q_chromosome_sha256,
        "q_segments_sha256": json_hash(q_segment_rows),
        "flank_query_sha256": wrapped_fasta_sha256(flank_records),
        "donor_set_id": donor_set["donor_set_id"],
        "donor_target_sha256": donor_set["fasta_sha256"],
        "tool": minimap,
        "parameters": parameters,
    }
    fingerprint = json_hash(fingerprint_payload)
    chromosome_key = stable_id("chr", chromosome, 16)
    cache_parent = workspace_join(server_dir, f"grt/cache/{cache_scope}/{stage}/{chromosome_key}")
    cache_dir = cache_parent / fingerprint
    checkpoint_path = cache_dir / "cache.json"
    if checkpoint_path.is_file():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            output_hashes = checkpoint.get("output_hashes", {})
            output_stamps = checkpoint.get("output_stamps") or {}
            if (
                checkpoint.get("input_fingerprint") == fingerprint
                and checkpoint.get("status") == "success"
                and output_hashes.get("flanks.fa") == fingerprint_payload["flank_query_sha256"]
                and output_hashes.get("result.paf")
                and all(
                    verify_sealed_file(
                        cache_dir / name,
                        expected_hash,
                        stamp=output_stamps.get(name),
                        check_header=True,
                        hasher=sha256_file,
                    )
                    for name, expected_hash in output_hashes.items()
                )
            ):
                try:
                    validate_paf(cache_dir / "result.paf", query_map, target_lengths)
                    return ChromosomeAlignmentPlan(cache_dir, fingerprint_payload, True)
                except SystemExit:
                    pass
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
    return ChromosomeAlignmentPlan(cache_dir, fingerprint_payload, False)


def cached_chromosome_alignment(
    server_dir: Path,
    stage: str,
    chromosome: str,
    q_input_sha256: str,
    q_chromosome_sha256: str,
    q_segment_rows: list[dict[str, object]],
    flank_records: list[tuple[str, str]],
    query_map: dict[str, tuple[dict[str, object], str]],
    donor_set: dict[str, str],
    donor_has_records: bool,
    target_lengths: dict[str, int],
    minimap: dict[str, str],
    parameters: dict[str, object],
    threads: int,
    cache_scope: str = "step1",
    alignment_runner=None,
) -> tuple[Path, bool, str]:
    plan = plan_chromosome_alignment(server_dir, stage, chromosome, q_input_sha256, q_chromosome_sha256,
                                     q_segment_rows, flank_records, query_map, donor_set, target_lengths,
                                     minimap, parameters, cache_scope)
    return materialize_chromosome_alignment(plan, server_dir, flank_records, query_map, donor_set,
                                            donor_has_records, target_lengths, minimap, threads, alignment_runner)


def materialize_chromosome_alignment(plan, server_dir, flank_records, query_map, donor_set, donor_has_records,
                                     target_lengths, minimap, threads, alignment_runner=None):
    cache_dir, fingerprint_payload = plan.directory, plan.payload
    cache_parent, fingerprint = cache_dir.parent, cache_dir.name
    chromosome_key = cache_parent.name
    if plan.hit:
        return cache_dir, True, chromosome_key
    stage, chromosome = fingerprint_payload["stage"], fingerprint_payload["chr"]
    parameters = fingerprint_payload["parameters"]
    cache_parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{fingerprint}.", dir=cache_parent))
    try:
        flank_path = temporary / "flanks.fa"
        write_fasta(flank_path, flank_records)
        paf_path = temporary / "result.paf"
        if flank_records and donor_has_records and alignment_runner is not None:
            alignment_runner(flank_path, paf_path, temporary)
        elif flank_records and donor_has_records:
            run_minimap(
                str(minimap["resolved"]),
                threads,
                workspace_join(server_dir, donor_set["fasta_relpath"]),
                flank_path,
                paf_path,
                temporary,
                keep_all_chains=bool(parameters.get("keep_all_chains", False)),
                seed_flags=mapping_flags(minimap),
            )
        else:
            paf_path.write_bytes(b"")
            (temporary / "command.txt").write_text(
                "skipped: chromosome has no valid flank query or frozen D0 is empty\n",
                encoding="utf-8",
                newline="",
            )
            (temporary / "stdout.log").write_text("", encoding="utf-8")
            (temporary / "stderr.log").write_text("", encoding="utf-8")
        validate_paf(paf_path, query_map, target_lengths)
        output_names = ["flanks.fa", "result.paf", "command.txt", "stdout.log", "stderr.log"]
        if (temporary / "batch_provenance.json").is_file():
            output_names.append("batch_provenance.json")
        checkpoint = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "stage": stage,
            "chr": chromosome,
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": fingerprint_payload,
            "output_hashes": {
                name: sha256_file(temporary / name) for name in output_names
            },
        }
        (temporary / "cache.json").write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
        os.replace(temporary, cache_dir)
        return cache_dir, False, chromosome_key
    except BaseException:
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            # Separate attempts in one process must never overwrite earlier evidence.
            failed_dir = Path(tempfile.mkdtemp(prefix=f"{stage}-{chromosome_key}-", dir=failed_root))
            os.replace(temporary, failed_dir)
            print(f"[lgz] Failed alignment evidence retained: {failed_dir}", file=sys.stderr)
        raise


_RESULT_TABLES = {'usage_rows': ('usage.tsv', USAGE_FIELDS), 'evidence_rows': ('evidence.tsv', EVIDENCE_FIELDS)}


class ResultRows:
    """Re-iterable sealed stage output, plus post-reconciliation retained usage."""
    def __init__(self, path, fields, count):
        self.path, self.fields, self.count = path, fields, count
        self.extra = []

    def append(self, row):
        self.extra.append(row)

    def __len__(self):
        return self.count + len(self.extra)

    def __iter__(self):
        count = 0
        for row in iter_tsv(self.path, self.fields):
            count += 1
            yield row
        if count != self.count:
            raise ValueError('stage result sidecar count mismatch')
        yield from self.extra


def write_result_manifest(directory, result):
    """Small results retain the inline v2 API. Large tables already have exact TSVs."""
    payload = dict(result)
    if any((directory / name).stat().st_size >= 1 << 20 for name, _ in _RESULT_TABLES.values()):
        payload['result_storage'] = 'lgz_result_tables_v1'
        payload['tables'] = {
            field: dict(count=len(payload.pop(field)), sha256=sha256_file(directory/name))
            for field, (name, _) in _RESULT_TABLES.items()
        }
    atomic_write_json(directory/'result.json', payload)


def load_result_manifest(root, path, checkpoint):
    result = json.loads(path.read_bytes())
    if not isinstance(result, dict) or 'result_storage' not in result:
        return result
    if (result.pop('result_storage') != 'lgz_result_tables_v1' or set(result['tables']) != set(_RESULT_TABLES)
            or result['stage'] not in ('step2', 'step3')):
        raise ValueError('invalid stage result table manifest')
    hashes = checkpoint['output_hashes']
    tables = result.pop('tables')
    for field, (name, fields) in _RESULT_TABLES.items():
        table = path.with_name(name)
        entry = tables[field]
        logical = f"grt/evidence/{result['stage']}/{name}"
        if (entry['sha256'] != sha256_file(table) or not isinstance(entry['count'], int) or entry['count'] < 0
                or hashes.get(logical, hashes.get(table.relative_to(root).as_posix())) != entry['sha256']):
            raise ValueError('stage result table is not sealed')
        result[field] = ResultRows(table, fields, entry['count'])
    return result
