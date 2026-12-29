"""Native calls share validated typed conversions and optional pre-filter SAM streams, never filtered alignments."""

import csv
import gzip
import hashlib
import json
import os

try:
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        fast_digest,
        file_stat_stamp,
        stat_stamp_matches,
        strict_verify,
        verify_sealed_file,
    )
except ModuleNotFoundError:
    from .runtime_verification import (
        FAST_STAT_MIN_BYTES,
        fast_digest,
        file_stat_stamp,
        stat_stamp_matches,
        strict_verify,
        verify_sealed_file,
    )
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import uuid
from project_minimap import project_policy, mapping_flags
from refinement_presets import effective_telomere as effective_degap, needs_degap_parts
from refinement_read_subtraction import (
    _resolve_baseline_sha256,
    find_verified_terminal_safe_pool,
    prepare_read_subtraction_for_conversions,
)
from refinement_reads import prepare_degap_parts, prepare_degap_parts_for_subtraction, shared_cache
from refinement_recipes import _conversion_flight, prepare_native_reads
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from telomere_alignment_cache import (
    AlignmentCacheError,
    CacheQuotaError,
    TelomereAlignmentCache,
    _read_regular_bytes_once,
    single_part_index_size_arg,
    validate_producer_receipt,
)
from telomere_tools import resolve, load_lock, runtime_path, python_command
from workspace_migration import durable_json, sync_directories

BAM_READY_SCHEMA = "cgat.telomere-bam-ready.v1"


def alignment_cache_producer_threads(threads: int) -> int:
    """Compute minimap2 thread count for shared TelomereAlignmentCache prewarm."""
    if type(threads) is not int or threads < 1:
        raise ValueError(f"threads must be a positive integer, got {threads!r}")
    if threads >= 4:
        return max(1, threads - 2)
    return max(1, threads - 1)


def _resolve_mapping_binaries() -> tuple[str, str]:
    prefix_sam = Path(sys.prefix) / "bin/samtools"
    prefix_mapper = Path(sys.prefix) / "bin/minimap2"
    sam = str(prefix_sam) if prefix_sam.is_file() else (shutil.which("samtools") or str(prefix_sam))
    mapper = str(prefix_mapper) if prefix_mapper.is_file() else (shutil.which("minimap2") or str(prefix_mapper))
    return sam, mapper


def _write_targets_bed(bed_path: Path, parent, targets) -> None:
    with bed_path.open("x") as out:
        for k in targets:
            c, s = k.rsplit(".", 1)
            n = parent.records[c][1]
            a, b = (0, min(n, 50000)) if s == "L" else (max(0, n - 50000), n)
            out.write(f"{c}\t{a}\t{b}\n")


def _canonical_lgz_baseline(layout, parent_path: Path) -> Path:
    """Resolve 05_final/00_lgz/assembly.fa back to its byte-identical q4_relpath when present."""
    try:
        if parent_path != layout.path("05_final/00_lgz/assembly.fa"):
            return parent_path
        final = json.loads(layout.path("metadata/grt_final_path.json").read_bytes())
        source = layout.path(final["q4_relpath"])
        if (
            not source.is_symlink()
            and source.is_file()
            and source != parent_path
            and _resolve_baseline_sha256(source) == _resolve_baseline_sha256(parent_path)
        ):
            return source
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return parent_path


def _alignment_pool(layout, parent_path, conversion, platform, policy, threads):
    """Find the same verified terminal IDs for prewarm and both consumers."""
    return find_verified_terminal_safe_pool(
        conversion, parent_path, platform, policy=policy, allow_step3_reuse=True, threads=threads
    )


def prewarm_alignment_cache(
    layout,
    parent,
    census,
    groups,
    threads,
    *,
    parent_lineage=None,
    work_dir: Path,
    alignment_cache=None,
) -> dict:
    """Pre-populate shared TelomereAlignmentCache once at full node thread budget.

    Stages ref.fa (hardlinked/copied with preserved mtime, never symlinked),
    ref.fa.fai, and targets.bed in an isolated temporary directory so the
    computed cache key and minimap2/samtools argv are bit-exact to teloclip
    and telocomp consumers.
    """
    cache_threads = alignment_cache_producer_threads(threads)
    prepared = prepare_native_reads("teloclip", groups, shared_cache(layout))
    conversions = prepared.get("conversions") or {}
    if not conversions:
        return {"warmed": False, "threads": None, "platforms": {}}

    active_cache = (
        alignment_cache
        if isinstance(alignment_cache, TelomereAlignmentCache)
        else TelomereAlignmentCache(
            Path(alignment_cache) if alignment_cache is not None else layout.path(".runtime/telomere/alignment_cache")
        )
    )
    policy = project_policy(layout.root)
    targets = list(census["targets"])
    sam, mapper = _resolve_mapping_binaries()

    prewarm_dir = Path(work_dir) / f"align-prewarm-{uuid.uuid4().hex}"
    prewarm_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        ref_fa = prewarm_dir / "ref.fa"
        parent_path = Path(parent.path)
        linked = False
        if not parent_path.is_symlink():
            try:
                os.link(parent_path, ref_fa)
                linked = True
            except OSError:
                linked = False
        if not linked:
            shutil.copy2(parent_path, ref_fa)

        proc_env = {**os.environ, "MPLCONFIGDIR": str(prewarm_dir / "mpl"), "OPENBLAS_NUM_THREADS": "1"}
        log = prewarm_dir / "commands.log"
        faidx_cmd = (sam, "faidx", "ref.fa")
        with log.open("ab") as out:
            out.write((shlex.join(list(map(str, faidx_cmd))) + "\n").encode())
            out.flush()
            subprocess.run(
                faidx_cmd,
                cwd=prewarm_dir,
                check=True,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=proc_env,
            )
        ref_fai = prewarm_dir / "ref.fa.fai"
        targets_bed = prewarm_dir / "targets.bed"
        _write_targets_bed(targets_bed, parent, targets)
        effective_lineage = (
            dict(parent_lineage)
            if parent_lineage is not None
            else {
                "parent_path": str(parent_path.resolve()),
                "reference_fai_sha256": sha256_file(ref_fai),
            }
        )

        platforms = {}
        for kind, conv in conversions.items():
            subset_spec = _alignment_pool(layout, parent_path, conv, kind, policy, cache_threads)
            cached = active_cache.get_or_produce(
                ref_fasta=ref_fa,
                ref_fai=ref_fai,
                targets_bed=targets_bed,
                converted_fasta=Path(conv["fasta"]),
                conversion_binding=conv["binding"],
                platform=kind,
                mapper=Path(mapper),
                samtools=Path(sam),
                mapper_policy=policy,
                threads=cache_threads,
                parent_lineage=effective_lineage,
                target_ends=targets,
                cwd=prewarm_dir,
                log_path=log,
                env=proc_env,
                subset_spec=subset_spec,
            )
            binding = validate_producer_receipt(cached.producer_receipt_path, cached.producer_receipt_sha256)["binding"]
            pool = binding.get("subset_pool", {}).get("pool_kind", "full")
            platforms[kind] = {"key": cached.key, "reused": cached.reused, "pool": pool}
        return {"warmed": True, "threads": cache_threads, "platforms": platforms}
    finally:
        shutil.rmtree(prewarm_dir, ignore_errors=True)


def bind_reads(evidence, conversions):
    wanted = {r for c in evidence.values() for r in c["reads"]}
    found = {}
    for kind, conv in conversions.items():
        if not wanted:
            break
        with gzip.open(Path(conv["fasta"]).with_name("read_ids.tsv.gz"), "rt") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                r = row["converted_id"]
                if r not in wanted:
                    continue
                if r in found:
                    raise ValueError("ambiguous converted molecule")
                raw = conv["binding"]["inputs"][int(row["input_index"]) - 1]
                found[r] = dict(
                    input_sha256=raw["sha256"],
                    original_id=row["original_id"],
                    converted_id=r,
                    record_index=int(row["record_index"]),
                    platform=kind,
                    conversion=fingerprint(conv["binding"]),
                )
    if wanted != found.keys():
        raise ValueError("unbound winning read(s)")
    for c in evidence.values():
        c["bindings"] = [found[r] for r in c["reads"]]


def _source_signature(path: Path) -> tuple:
    st = path.stat()
    if not strict_verify():
        return st.st_size, st.st_mtime_ns
    ident = (st.st_dev, st.st_ino, st.st_size, st.st_mode, st.st_mtime_ns, st.st_ctime_ns)
    return ident, sha256_file(path)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_contained_regular_dir(root: Path, directory: Path) -> None:
    """Verify all existing ancestors are non-symlinked and contained in root BEFORE creating any directory.

    Fsyncs every newly created directory level up to its parent.
    """
    root_resolved = root.resolve()
    if strict_verify() and root.is_symlink() or not root_resolved.is_dir():
        raise AlignmentCacheError(f"workspace root is invalid or symlinked: {root}")
    try:
        rel = directory.relative_to(root)
    except ValueError:
        try:
            rel = directory.relative_to(root_resolved)
        except ValueError as exc:
            raise AlignmentCacheError(f"directory escapes workspace root: {directory}") from exc
    if ".." in rel.parts:
        raise AlignmentCacheError(f"directory path contains parent traversal: {directory}")

    cursor = root_resolved
    to_create: list[Path] = []
    for part in rel.parts:
        cursor = cursor / part
        if strict_verify() and cursor.is_symlink():
            raise AlignmentCacheError(f"refusing symlinked directory component inside workspace: {cursor}")
        if cursor.exists():
            if not cursor.is_dir():
                raise AlignmentCacheError(f"expected directory inside workspace, found non-directory: {cursor}")
            if not cursor.resolve().is_relative_to(root_resolved):
                raise AlignmentCacheError(f"directory component escapes workspace root: {cursor}")
        else:
            to_create.append(cursor)

    for new_dir in to_create:
        try:
            new_dir.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            pass
        try:
            info = new_dir.lstat()
        except OSError as exc:
            raise AlignmentCacheError(f"workspace directory unreadable after creation: {new_dir}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise AlignmentCacheError(f"refusing symlinked or non-directory component inside workspace: {new_dir}")
        if not new_dir.resolve().is_relative_to(root_resolved):
            raise AlignmentCacheError(f"directory component escapes workspace root: {new_dir}")
        sync_directories(new_dir.parent)


def _write_exact_durable_bytes(dest: Path, payload: bytes, *, contained_root: Path | None = None) -> None:
    if contained_root is not None:
        _ensure_contained_regular_dir(contained_root, dest.parent)
    else:
        if dest.parent.is_symlink():
            raise AlignmentCacheError(f"durable receipt parent directory must not be a symlink: {dest.parent}")
        missing: list[Path] = []
        cursor = dest.parent
        while not cursor.exists():
            if strict_verify() and cursor.is_symlink():
                raise AlignmentCacheError(f"durable receipt ancestor is a broken symlink: {cursor}")
            missing.append(cursor)
            cursor = cursor.parent
        if cursor.is_symlink() or not cursor.is_dir():
            raise AlignmentCacheError(f"durable receipt parent is not a regular directory: {cursor}")
        for new_dir in reversed(missing):
            try:
                new_dir.mkdir(mode=0o700, exist_ok=False)
            except FileExistsError:
                pass
            try:
                info = new_dir.lstat()
            except OSError as exc:
                raise AlignmentCacheError(f"durable receipt directory unreadable: {new_dir}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise AlignmentCacheError(f"durable receipt directory is symlinked or not a directory: {new_dir}")
            sync_directories(new_dir.parent)

    if dest.is_symlink():
        raise AlignmentCacheError(f"durable producer receipt path must not be a symlink: {dest}")
    if contained_root is not None and not dest.parent.resolve().is_relative_to(contained_root.resolve()):
        raise AlignmentCacheError(f"durable producer receipt parent escapes workspace root: {dest.parent}")

    if dest.exists():
        existing = _read_regular_bytes_once(dest, "existing durable producer receipt")
        if hashlib.sha256(existing).hexdigest() == hashlib.sha256(payload).hexdigest():
            return
        raise AlignmentCacheError(f"conflicting existing durable producer receipt at {dest}")

    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        tmp.chmod(tmp.stat().st_mode & ~0o222)
        os.replace(tmp, dest)
        sync_directories(dest.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _persist_durable_producer_receipt(layout, job: Path, kind: str, cached) -> str:
    """Persist an exact byte-identical copy of the verified producer receipt inside layout.root.

    Checks non-symlinked containment of every ancestor BEFORE creating any directory or file,
    and always returns a strictly contained workspace-relative POSIX path.
    """
    raw = _read_regular_bytes_once(cached.producer_receipt_path, "producer receipt")
    if hashlib.sha256(raw).hexdigest() != cached.producer_receipt_sha256:
        raise AlignmentCacheError("producer receipt checksum mismatch while persisting durable workspace copy")

    ws_root = layout.root.resolve()
    job_in_ws = False
    try:
        job_rel = job.relative_to(layout.root)
        if ".." not in job_rel.parts:
            job_in_ws = True
    except ValueError:
        try:
            job_rel = job.relative_to(ws_root)
            if ".." not in job_rel.parts:
                job_in_ws = True
        except ValueError:
            job_in_ws = False

    if job_in_ws:
        durable_dest = ws_root / job_rel / "alignment_producers" / f"{kind}.producer.json"
        _write_exact_durable_bytes(durable_dest, raw, contained_root=ws_root)
    else:
        durable_dest = layout.path(f".runtime/telomere/producer_receipts/{cached.producer_receipt_sha256}.json")
        _write_exact_durable_bytes(durable_dest, raw, contained_root=ws_root)
        # Also write an attempt-local copy for diagnostics.
        _write_exact_durable_bytes(job / "alignment_producers" / f"{kind}.producer.json", raw)

    validate_producer_receipt(durable_dest, cached.producer_receipt_sha256)

    rel = durable_dest.resolve().relative_to(ws_root).as_posix()
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        raise AlignmentCacheError(f"non-portable producer receipt relpath: {rel!r}")
    if layout.path(rel).resolve() != durable_dest.resolve():
        raise AlignmentCacheError(f"durable producer receipt path escapes workspace layout: {rel!r}")
    return rel


def verify_committed_bam_pair(cwd: Path, bam: str) -> dict:
    """Verify an atomically committed BAM + BAI pair via its post-sync completion marker."""
    ready_path = Path(cwd) / f"{bam}.ready"
    raw = _read_regular_bytes_once(ready_path, "BAM publication completion marker")
    try:
        marker = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AlignmentCacheError(f"invalid BAM completion marker JSON: {exc}") from exc
    if (
        not isinstance(marker, dict)
        or marker.get("schema") != BAM_READY_SCHEMA
        or marker.get("bam") != bam
        or marker.get("bai") != bam + ".bai"
    ):
        raise AlignmentCacheError("invalid BAM publication completion marker")
    bam_path = Path(cwd) / bam
    bai_path = Path(cwd) / (bam + ".bai")
    if bam_path.is_symlink() or not bam_path.is_file():
        raise AlignmentCacheError(f"committed BAM missing or symlinked: {bam_path}")
    if bai_path.is_symlink() or not bai_path.is_file():
        raise AlignmentCacheError(f"committed BAI missing or symlinked: {bai_path}")
    for label, p, sha_key, stat_key in (
        ("BAM", bam_path, "bam_sha256", "bam_stat"),
        ("BAI", bai_path, "bai_sha256", "bai_stat"),
    ):
        expected = marker.get(sha_key)
        stamp = marker.get(stat_key)
        size = p.stat().st_size
        if strict_verify() or size < FAST_STAT_MIN_BYTES:
            if sha256_file(p) != expected:
                raise AlignmentCacheError(f"committed {label} digest mismatch: {p}")
        elif stamp is not None:
            if not stat_stamp_matches(p, stamp, allow_symlink=False) or (
                not verify_sealed_file(p, expected, stamp=stamp, strict=False, check_header=True, allow_symlink=False, hasher=sha256_file)
            ):
                raise AlignmentCacheError(f"committed {label} stat mismatch: {p}")
        else:
            # Legacy pre-stamp .ready marker on existing workspaces: verify framing + non-empty.
            if not verify_sealed_file(p, expected, strict=False, check_header=True, allow_symlink=False, hasher=sha256_file):
                raise AlignmentCacheError(f"committed {label} digest mismatch: {p}")
    return marker


def _cleanup_consumer_partials(cwd: Path, bam: str) -> None:
    """Remove attempt-owned interrupted staging dirs and un-fenced partial BAM/BAI files."""
    cwd = Path(cwd)
    prefix = f".bam-stage-{bam}-"
    removed = False
    for child in list(cwd.iterdir()):
        if child.name.startswith(prefix):
            if child.is_symlink() or child.is_file():
                child.unlink(missing_ok=True)
            elif child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            removed = True
    ready_path = cwd / f"{bam}.ready"
    if not ready_path.exists():
        for partial in (cwd / bam, cwd / (bam + ".bai")):
            if partial.exists() or partial.is_symlink():
                partial.unlink(missing_ok=True)
                removed = True
    if removed:
        sync_directories(cwd)


def _run_consumer_pipeline(*, cached, sam, bam, filt_cmd, sort_cmd, cwd, log_path, env, sam_stream=None):
    """Stream authenticated SAM into filt | samtools sort in an isolated stage and commit BAM+BAI with a ready fence."""
    owns_stream = sam_stream is None
    if owns_stream:
        # Authenticate stored and logical SAM bytes upfront before launching any child process.
        sam_stream = cached.open_stream()
    try:
        _cleanup_consumer_partials(cwd, bam)
        stage_dir = cwd / f".bam-stage-{bam}-{uuid.uuid4().hex}"
        stage_dir.mkdir(mode=0o700, exist_ok=False)
        p_filt = None
        p_sort = None
        committed_any = False
        committed_ready = False
        try:
            with log_path.open("ab") as log_out:
                header = (
                    f"# [telomere-alignment-cache] consumer key={cached.key} reused={cached.reused}\n"
                    + shlex.join(list(map(str, filt_cmd)))
                    + " | "
                    + shlex.join(list(map(str, sort_cmd)))
                    + "\n"
                )
                log_out.write(header.encode("utf-8"))
                log_out.flush()
                try:
                    p_filt = subprocess.Popen(
                        filt_cmd,
                        cwd=cwd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=log_out,
                        env=env,
                    )
                    # Run samtools sort in stage_dir with exact native argv so @PG CL matches
                    # direct mode while ensuring no incomplete BAM ever appears at cwd/bam.
                    p_sort = subprocess.Popen(
                        sort_cmd,
                        cwd=stage_dir,
                        stdin=p_filt.stdout,
                        stdout=log_out,
                        stderr=log_out,
                        env=env,
                    )
                    p_filt.stdout.close()
                    broken_pipe = False
                    try:
                        total = 0
                        last = b""
                        for chunk in iter(lambda: sam_stream.read(1024 * 1024), b""):
                            total += len(chunk)
                            last = chunk[-1:]
                            try:
                                p_filt.stdin.write(chunk)
                            except BrokenPipeError:
                                broken_pipe = True
                                break
                        if not broken_pipe and (total != cached.uncompressed_bytes or last != b"\n"):
                            raise AlignmentCacheError("incomplete cached SAM stream")
                    finally:
                        try:
                            p_filt.stdin.close()
                        except BrokenPipeError:
                            broken_pipe = True
                    rc_sort = p_sort.wait()
                    rc_filt = p_filt.wait()
                finally:
                    for proc in (p_sort, p_filt):
                        if proc is not None:
                            for pipe in (proc.stdout, proc.stdin, proc.stderr):
                                if pipe is not None and not pipe.closed:
                                    try:
                                        pipe.close()
                                    except OSError:
                                        pass
                            if proc.poll() is None:
                                try:
                                    proc.terminate()
                                    proc.wait(timeout=5)
                                except (OSError, subprocess.TimeoutExpired):
                                    try:
                                        proc.kill()
                                        proc.wait(timeout=5)
                                    except (OSError, subprocess.SubprocessError):
                                        pass

                if rc_filt != 0:
                    raise subprocess.CalledProcessError(rc_filt, filt_cmd)
                if rc_sort != 0:
                    raise subprocess.CalledProcessError(rc_sort, sort_cmd)
                if broken_pipe:
                    raise RuntimeError(
                        "telomere alignment consumer filter closed stdin before reading complete SAM stream"
                    )

                for post_cmd in ([sam, "quickcheck", bam], [sam, "index", bam]):
                    log_out.write((shlex.join(list(map(str, post_cmd))) + "\n").encode("utf-8"))
                    log_out.flush()
                    subprocess.run(
                        post_cmd,
                        cwd=stage_dir,
                        check=True,
                        stdout=log_out,
                        stderr=subprocess.STDOUT,
                        env=env,
                    )

            staged_bam = stage_dir / bam
            staged_bai = stage_dir / (bam + ".bai")
            if not staged_bam.is_file() or not staged_bai.is_file():
                raise RuntimeError("staged BAM or BAI missing after consumer pipeline")

            bam_sha = fast_digest(staged_bam)
            bai_sha = fast_digest(staged_bai)
            _fsync_file(staged_bam)
            _fsync_file(staged_bai)
            sync_directories(stage_dir)

            final_bam = cwd / bam
            final_bai = cwd / (bam + ".bai")
            committed_any = True
            os.replace(staged_bam, final_bam)
            os.replace(staged_bai, final_bai)
            sync_directories(cwd)

            durable_json(
                cwd / f"{bam}.ready",
                {
                    "schema": BAM_READY_SCHEMA,
                    "bam": bam,
                    "bam_sha256": bam_sha,
                    "bam_stat": file_stat_stamp(final_bam),
                    "bai": bam + ".bai",
                    "bai_sha256": bai_sha,
                    "bai_stat": file_stat_stamp(final_bai),
                },
            )
            committed_ready = True
        except BaseException:
            if committed_any and not committed_ready:
                (cwd / f"{bam}.ready").unlink(missing_ok=True)
                (cwd / bam).unlink(missing_ok=True)
                (cwd / (bam + ".bai")).unlink(missing_ok=True)
            raise
        finally:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
    finally:
        if owns_stream:
            sam_stream.close()


def execute(
    tool,
    layout,
    job,
    parent,
    census,
    groups,
    threads,
    *,
    alignment_cache=None,
    use_shared_cache=None,
    parent_lineage=None,
    alignment_cache_threads=None,
):
    if alignment_cache_threads is not None and (
        type(alignment_cache_threads) is not int or alignment_cache_threads < 1
    ):
        raise ValueError(f"alignment_cache_threads must be a positive integer, got {alignment_cache_threads!r}")
    runtime = resolve(tool)
    lock = load_lock()
    home = runtime_path(Path(sys.prefix), tool, lock)
    if tool == "degap":
        prepared = prepare_native_reads("degap", groups, shared_cache(layout), shared_degap=True, include_degap_parts=False)
    else:
        prepared = prepare_native_reads(tool, groups, shared_cache(layout))
    shutil.copy2(parent.path, job / "ref.fa")  # Preserve source mtime across independent consumer jobs.
    motif = census["motif"]
    targets = census["targets"]
    policy = project_policy(layout.root)
    log = job / "commands.log"
    proc_env = {**os.environ, "MPLCONFIGDIR": str(job / "mpl"), "OPENBLAS_NUM_THREADS": "1"}

    def run(*cmd):
        with log.open("ab") as out:
            out.write((shlex.join(list(map(str, cmd))) + "\n").encode())
            out.flush()
            subprocess.run(
                cmd,
                cwd=job,
                check=True,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=proc_env,
            )

    if use_shared_cache is False:
        active_cache = None
    elif alignment_cache is not None:
        active_cache = (
            alignment_cache
            if isinstance(alignment_cache, TelomereAlignmentCache)
            else TelomereAlignmentCache(Path(alignment_cache))
        )
    elif use_shared_cache is True:
        active_cache = TelomereAlignmentCache(layout.path(".runtime/telomere/alignment_cache"))
    else:
        active_cache = None

    shared_alignment_producers = {}
    degap_params = None
    read_subtraction = {}

    (job / "native-started").touch(exist_ok=False)
    if tool == "degap":
        from telomere_telseeker import execute as seek

        degap_params = effective_degap(layout.root)
        sub_mode = degap_params.get("read_subtraction", "auto")
        baseline_bp = sum(n for _, n, _ in parent.records.values()) or None
        if sub_mode in ("shadow", "auto") and prepared.get("conversions"):
            sub_baseline = _canonical_lgz_baseline(layout, Path(parent.path))
            read_subtraction = prepare_read_subtraction_for_conversions(
                prepared["conversions"],
                sub_baseline,
                mode=sub_mode,
                threads=threads,
                policy=policy,
                motif=motif,
                allow_step3_reuse=True,
                target_count=len(targets),
                baseline_bp=baseline_bp,
            )
        if prepared.get("conversions"):
            cache_root = shared_cache(layout)
            for kind, conversion in prepared["conversions"].items():
                sub = read_subtraction.get(kind)
                if sub and sub.get("mode") == "auto":
                    sub_fasta = Path(sub["output_fasta"])
                    # ExternalReads binds degap-parts-v1/parts.json to the literal manifest SHA;
                    # only share degap-parts-v1 on the canonical read-subtraction.json receipt.
                    if (
                        Path(sub["receipt_path"]).name == "read-subtraction.json"
                        and needs_degap_parts(degap_params, sub_fasta)
                    ):
                        parts_dir = prepare_degap_parts_for_subtraction(sub)
                        if parts_dir is not None:
                            sub["parts"] = str(parts_dir)
                    continue
                fasta_path = Path(conversion["fasta"])
                if needs_degap_parts(degap_params, fasta_path):
                    with _conversion_flight(cache_root, groups[kind]):
                        conversion["parts"] = str(prepare_degap_parts(conversion))
        proposal, status, evidence = seek(
            layout.root,
            job,
            parent,
            motif,
            targets,
            prepared,
            threads,
            degap_parameters=degap_params,
            read_subtraction=read_subtraction,
            cache_root=shared_cache(layout),
        )
    else:
        from telomere_teloclip import TeloclipProjection

        index_size_arg = single_part_index_size_arg(sum(n for _, n, _ in parent.records.values()))
        sam, mapper = _resolve_mapping_binaries()
        run(sam, "faidx", "ref.fa")
        _write_targets_bed(job / "targets.bed", parent, targets)
        effective_lineage = None
        if active_cache is not None and tool in {"teloclip", "telocomp"}:
            effective_lineage = (
                dict(parent_lineage)
                if parent_lineage is not None
                else {
                    "parent_path": str(Path(parent.path).resolve()),
                    "reference_fai_sha256": sha256_file(job / "ref.fa.fai"),
                }
            )
        bams = {}
        clip = python_command(home, tool, "from teloclip.cli import main; main()")
        for kind, conv in prepared["conversions"].items():
            bam = kind + ".bam"
            bams[kind] = bam
            filt = (
                [*clip, "filter", "--ref-idx", "ref.fa.fai", "--motifs", motif]
                if tool == "teloclip"
                else python_command(
                    home,
                    tool,
                    "from telocomp_Filter_1 import processSamlines, read_fai; processSamlines(sys.stdin, read_fai('ref.fa.fai'))",
                )
            )
            sort_cmd = [sam, "sort", "-m", "256M", "-o", bam, "-"]
            cached = None
            sam_stream = None
            if active_cache is not None and tool in {"teloclip", "telocomp"}:
                cache_threads = (
                    alignment_cache_threads if alignment_cache_threads is not None else max(1, threads - 3)
                )
                mapper_resolved = Path(mapper).resolve()
                sam_resolved = Path(sam).resolve()
                subset_spec = _alignment_pool(layout, Path(parent.path), conv, kind, policy, cache_threads)
                pre_sigs = {
                    "ref_fasta": _source_signature(job / "ref.fa"),
                    "ref_fai": _source_signature(job / "ref.fa.fai"),
                    "targets_bed": _source_signature(job / "targets.bed"),
                    "converted_fasta": _source_signature(Path(conv["fasta"])),
                    "mapper": _source_signature(mapper_resolved),
                    "samtools": _source_signature(sam_resolved),
                }
                try:
                    cached = active_cache.get_or_produce(
                        ref_fasta=job / "ref.fa",
                        ref_fai=job / "ref.fa.fai",
                        targets_bed=job / "targets.bed",
                        converted_fasta=Path(conv["fasta"]),
                        conversion_binding=conv["binding"],
                        platform=kind,
                        mapper=Path(mapper),
                        samtools=Path(sam),
                        mapper_policy=policy,
                        threads=cache_threads,
                        parent_lineage=effective_lineage,
                        target_ends=list(targets),
                        cwd=job,
                        log_path=log,
                        env=proc_env,
                        subset_spec=subset_spec,
                    )
                    # Authenticate and spool BEFORE spawning children so pre-child spool
                    # quota/space pressure uses the same source+binary-revalidated fallback.
                    sam_stream = cached.open_stream()
                except CacheQuotaError as exc:
                    if sam_stream is not None:
                        sam_stream.close()
                        sam_stream = None
                    # Revalidate all 4 data sources AND both binaries before falling back to direct.
                    post_sigs = {
                        "ref_fasta": _source_signature(job / "ref.fa"),
                        "ref_fai": _source_signature(job / "ref.fa.fai"),
                        "targets_bed": _source_signature(job / "targets.bed"),
                        "converted_fasta": _source_signature(Path(conv["fasta"])),
                        "mapper": _source_signature(Path(mapper).resolve()),
                        "samtools": _source_signature(Path(sam).resolve()),
                    }
                    if post_sigs != pre_sigs:
                        raise AlignmentCacheError(
                            "source inputs or binaries changed during cache quota fallback; refusing direct retry"
                        ) from exc
                    with log.open("ab") as out:
                        out.write(
                            f"# [telomere-alignment-cache] quota fallback to direct stream: {exc}\n".encode("utf-8")
                        )
                    cached = None
            if cached is not None:
                try:
                    _run_consumer_pipeline(
                        cached=cached,
                        sam=sam,
                        bam=bam,
                        filt_cmd=filt,
                        sort_cmd=sort_cmd,
                        cwd=job,
                        log_path=log,
                        env=proc_env,
                        sam_stream=sam_stream,
                    )
                finally:
                    if sam_stream is not None:
                        sam_stream.close()
                verify_committed_bam_pair(job, bam)
                receipt_rel = _persist_durable_producer_receipt(layout, job, kind, cached)
                shared_alignment_producers[kind] = {
                    "producer_receipt_relpath": receipt_rel,
                    "producer_receipt_sha256": cached.producer_receipt_sha256,
                    "uncompressed_sha256": cached.uncompressed_sha256,
                    "reused": cached.reused,
                }
            else:
                direct_reads_path = conv["fasta"]
                pipeline = [
                    [
                        mapper,
                        "-ax",
                        "map-" + kind,
                        "-I",
                        index_size_arg,
                        *mapping_flags(policy),
                        "-t",
                        str(max(1, threads - 3)),
                        "ref.fa",
                        direct_reads_path,
                    ],
                    [sam, "view", "-h", "-L", "targets.bed", "-"],
                    filt,
                    sort_cmd,
                ]
                run("bash", "-o", "pipefail", "-c", " | ".join(shlex.join(v) for v in pipeline))
                run(sam, "quickcheck", bam)
                run(sam, "index", bam)
        (job / "mapping.json").write_text(json.dumps(dict(bams=bams, motif=motif, targets=targets)))
        if tool == "teloclip":
            bam = next(iter(bams.values()))
            if len(bams) > 1:
                bam = "combined.bam"
                run(sam, "merge", "-o", bam, *bams.values())
                run(sam, "index", bam)
            run(
                *clip,
                "extend",
                bam,
                "ref.fa",
                "--count-motifs",
                motif,
                "--output-fasta",
                "proposal.fa",
                "--stats-report",
                "extend.txt",
                "--overhang-log",
                "overhang.tsv",
            )
            evidence = TeloclipProjection(job / "extend.txt", job / "overhang.tsv").certificates(
                parent, job / bam
            )
        else:
            driver = Path(__file__).with_name("telomere_telocomp.py").resolve()
            run(*python_command(home, tool, "import runpy; runpy.run_path(sys.argv[1])['build']()", driver))
            evidence = json.loads((job / "max-evidence.json").read_text())
            for c in evidence.values():
                c["extension"] = c["extension"].encode()
        proposal, status = job / "proposal.fa", "completed"
    bind_reads(evidence, prepared["conversions"])
    recipe_meta = dict(
        runtime_sha256=fingerprint(runtime),
        recipe=lock["tools"][tool]["recipe"],
        mapper_policy=policy,
        threads=threads,
        target_ends=targets,
        conversions={k: fingerprint(v["binding"]) for k, v in prepared["conversions"].items()},
    )
    if shared_alignment_producers:
        recipe_meta["shared_alignment_producers"] = shared_alignment_producers
    if degap_params is not None:
        recipe_meta["degap_presets"] = degap_params
    if tool == "degap":
        degap_defn = lock["tools"]["degap"]
        recipe_meta["degap_engine"] = {
            "revision": degap_defn["revision"],
            "source_sha256": degap_defn["source"]["sha256"],
        }
    if read_subtraction:
        recipe_meta["read_subtraction"] = {
            kind: {
                "mode": info["mode"],
                "receipt_path": info["receipt_path"],
                "receipt_sha256": info["receipt_sha256"],
                "output_fasta": info["output_fasta"],
                "baseline_sha256": info["baseline_sha256"],
                "motif": info.get("motif"),
                "reused_from_step3": bool(info.get("reused_from_step3")),
            }
            for kind, info in sorted(read_subtraction.items())
        }
    return proposal, status, evidence, recipe_meta
