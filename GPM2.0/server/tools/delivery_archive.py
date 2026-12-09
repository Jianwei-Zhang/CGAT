"""Delivery archive creation and finalized-report attachment."""
from __future__ import annotations

try:
    from workspace_layout import workspace_join, WorkspaceLayout
except ModuleNotFoundError:
    from .workspace_layout import workspace_join, WorkspaceLayout


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from .run_resources import execution_threads

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import contextlib
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading


def archive_options(root: Path) -> tuple[str, int]:
    path = workspace_join(root, "metadata/prepare_options.tsv")
    options = {}
    if path.is_file():
        with path.open(newline="", encoding="utf-8") as handle:
            options = {row["key"]: row["value"] for row in csv.DictReader(handle, delimiter="\t")}
    # Generated workspaces predating archive_format keep their ZIP contract.
    format_name = options.get("archive_format", "zip")
    if format_name not in {"zip", "tar.gz"}:
        raise ValueError(f"unsupported archive format: {format_name}")
    threads = execution_threads(int(options.get("threads", "1")), root=root)
    if threads < 1:
        raise ValueError("archive threads must be positive")
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    return format_name, min(threads, available)


def delivery_staging_root(root: Path) -> Path:
    layout = WorkspaceLayout.detect(root)
    if layout.version == 2:
        return workspace_join(root, ".runtime/delivery_staging/00_lgz")
    return root.parent / f".{root.name}.delivery-staging"


def delivery_staging_path(root: Path, kind: str) -> Path:
    if kind not in {"full", "light"}:
        raise ValueError(f"unsupported delivery kind: {kind}")
    return delivery_staging_root(root) / kind / root.name



def publish_delivery_staging(root: Path, kind: str, prepared: Path) -> Path:
    root = root.resolve()
    prepared = prepared.resolve()
    target = delivery_staging_path(root, kind)
    if prepared.name != root.name or not prepared.is_dir():
        raise ValueError(f"prepared delivery staging is invalid: {prepared}")
    staging_root = delivery_staging_root(root)
    staging_root.mkdir(parents=True, exist_ok=True)
    target_parent = target.parent
    backup = workspace_join(staging_root, f".{kind}.before-publish")
    if backup.exists():
        shutil.rmtree(backup)
    try:
        if target_parent.exists():
            os.replace(target_parent, backup)
        os.replace(prepared.parent, target_parent)
    except Exception:
        if backup.exists():
            if target_parent.exists():
                shutil.rmtree(target_parent)
            os.replace(backup, target_parent)
        raise
    shutil.rmtree(backup, ignore_errors=True)
    return target


def validate_delivery_staging(root: Path, kind: str) -> tuple[bool, str]:
    staging = delivery_staging_path(root, kind)
    if not staging.is_dir():
        return False, f"{kind} delivery staging is missing: {staging}"
    if not any(path.is_file() for path in staging.rglob("*")):
        return False, f"{kind} delivery staging is empty: {staging}"
    if (staging / "report").exists():
        return False, f"{kind} delivery staging unexpectedly contains a report: {staging}"
    return True, f"{kind} delivery staging is ready: {staging.name}"

def delivery_path(root: Path, kind: str) -> Path:
    format_name, _ = archive_options(root)
    if kind not in {"full", "light"}:
        raise ValueError("unknown project delivery kind")
    layout = WorkspaceLayout.detect(root)
    if layout.project_delivery:
        return layout.path(f"07_delivery/{layout.result_prefix}.{kind}.{format_name}")
    suffix = "" if kind == "full" else ".light"
    if layout.version == 2:
        return workspace_join(root, f"07_delivery/00_lgz/{root.name}{suffix}.{format_name}")
    return root.parent / f"{root.name}{suffix}.{format_name}"


@contextlib.contextmanager
def compressed_output(path):
    """Hash while persisting compressor output. Drain concurrently with tar input."""
    from concurrent.futures import ThreadPoolExecutor
    read_fd, write_fd = os.pipe()
    digest = hashlib.sha256()
    def drain():
        with os.fdopen(read_fd, "rb") as src, path.open("wb") as dst:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(chunk)
                digest.update(chunk)
    with ThreadPoolExecutor(max_workers=1) as pool:
        done = pool.submit(drain)
        try:
            with os.fdopen(write_fd, "wb") as out:
                yield out, digest
        finally:
            done.result()


def _zip_frame(stream, size):
    # EOCD may be followed by at most 65535 bytes of archive comment. Never
    # load the central directory (or read member data) for a framing check.
    if size < 22:
        return False
    stream.seek(-22, os.SEEK_END)
    tail = stream.read()
    if not (tail.startswith(b"PK\x05\x06") and tail[-2:] == bytes(2)):
        stream.seek(max(0, size - 65557))
        tail = stream.read()
    end = len(tail)
    while True:
        pos = tail.rfind(b"PK\x05\x06", 0, end)
        if pos < 0:
            return False
        if pos + 22 <= len(tail):
            disk, cd_disk, local, count, length, offset, comment = struct.unpack_from("<4H2LH", tail, pos + 4)
            if pos + 22 + comment == len(tail):
                break
        end = pos
    boundary = size - len(tail) + pos
    if boundary >= 20:
        stream.seek(boundary - 20)
        sig, loc_disk, loc, disks = struct.unpack("<4sLQL", stream.read(20))
        if sig == b"PK\x06\x07":
            if loc_disk or disks != 1 or loc + 56 > boundary - 20:
                return False
            stream.seek(loc)
            sig, n, _, _, disk, cd_disk, local, count, length, offset = struct.unpack("<4sQ2H2L4Q", stream.read(56))
            if sig != b"PK\x06\x06" or n < 44 or loc + 12 + n != boundary - 20:
                return False
            boundary = loc
    if disk or cd_disk or local != count or not count or length < count * 46 or offset + length != boundary:
        return False
    stream.seek(offset)
    return stream.read(4) == b"PK\x01\x02"


def validate_frame(path, format_name, tar_bytes=None):
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if format_name == "zip":
            valid = stream.read(4) == b"PK\x03\x04" and _zip_frame(stream, size)
        elif format_name == "tar.gz":
            valid = size >= 18 and stream.read(3) == b"\x1f\x8b\x08"
            if valid:
                stream.seek(-4, os.SEEK_END)
                unpacked, = struct.unpack("<I", stream.read(4))
                valid = unpacked % 512 == 0 if tar_bytes is None else unpacked == tar_bytes % (1 << 32)
        else:
            raise ValueError(f"unsupported archive format: {format_name}")
    if not valid:
        raise ValueError(f"invalid {format_name} delivery archive frame: {path}")


class _CountWritten:
    def __init__(self, pipe):
        self.pipe = pipe
        self.size = 0

    def write(self, data):
        written = self.pipe.write(data)
        self.size += written
        return written


DEFAULT_ARCHIVE_COMPRESS_LEVEL = "1"
ARCHIVE_COMPRESS_LEVEL_ENV = "GPM_ARCHIVE_COMPRESS_LEVEL"


def archive_compress_level() -> str:
    raw = os.environ.get(ARCHIVE_COMPRESS_LEVEL_ENV)
    if raw is None or raw == "":
        return DEFAULT_ARCHIVE_COMPRESS_LEVEL
    level = raw.strip()
    if level not in {"1", "2", "3", "4", "5", "6", "7", "8", "9"}:
        raise ValueError(
            f"invalid {ARCHIVE_COMPRESS_LEVEL_ENV}={raw!r}; expected an integer from 1 to 9"
        )
    return level


def _write_tar_gz(output: Path, threads: int, populate) -> str:
    level = archive_compress_level()
    pigz = shutil.which("pigz")
    if pigz is None:
        raise RuntimeError("pigz is required for tar.gz delivery; run server/install.sh or select --archive-format zip")
    with compressed_output(output) as (handle, digest), tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [pigz, f"-{level}", "-p", str(threads), "-c"], stdin=subprocess.PIPE, stdout=handle, stderr=errors,
        )
        try:
            counted = _CountWritten(process.stdin)
            with tarfile.open(fileobj=counted, mode="w|") as archive:
                populate(archive)
            process.stdin.close()
            code = process.wait()
            if code:
                errors.seek(0)
                raise RuntimeError(f"pigz exited {code}: {errors.read(8192).decode(errors='replace')}")
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
        finally:
            with contextlib.suppress(BrokenPipeError):
                process.stdin.close()

    validate_frame(output, "tar.gz", counted.size)
    return digest.hexdigest()


def create_archive(staging: Path, output: Path, format_name: str, threads: int) -> str:
    output.parent.mkdir(parents=True, exist_ok=True)
    # A failed compressor must not truncate an existing delivery or create a checkpoint.
    with tempfile.TemporaryDirectory(prefix=".compress-", dir=output.parent) as private:
        tmp = Path(private) / "archive"
        if format_name == "tar.gz":
            sha = _write_tar_gz(tmp, threads, lambda archive: archive.add(staging, arcname=staging.name))
        elif format_name == "zip":
            with compressed_output(tmp) as (handle, digest):
                subprocess.run(["zip", "-rq", "-", staging.name], stdout=handle, cwd=staging.parent, check=True)
            sha = digest.hexdigest()
            validate_frame(tmp, "zip")
        else:
            raise ValueError(f"unsupported archive format: {format_name}")
        os.replace(tmp, output)
        return sha



def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _copy_tar_members(archive, destination, source: Path, prefix: str) -> None:
    for member in archive:
        if member.name.rstrip("/") == prefix.rstrip("/") or member.name.startswith(prefix):
            raise ValueError(f"delivery archive already contains a report: {source}")
        if not (member.isfile() or member.isdir()):
            raise ValueError(f"unsupported delivery archive member: {member.name}")
        content = archive.extractfile(member) if member.isfile() else None
        try:
            destination.addfile(member, content)
        finally:
            if content is not None:
                content.close()


def _default_decompress_threads(threads: int | None = None) -> int:
    if threads is not None:
        return max(1, min(int(threads), 4))
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    return max(1, min(available, 4))


def _verify_gzip_zero_padding_only(path: Path) -> None:
    """Confirm trailing bytes after a gzip member are strictly zero padding, matching gzip.GzipFile."""
    with path.open("rb") as raw:
        raw.seek(0, os.SEEK_END)
        if raw.tell() < 1:
            raise gzip.BadGzipFile(f"empty gzip archive: {path}")
        raw.seek(-1, os.SEEK_END)
        if raw.read(1) != b"\x00":
            raise gzip.BadGzipFile(f"corrupt non-zero trailing bytes after gzip trailer: {path}")
        raw.seek(0)
        with gzip.GzipFile(fileobj=raw, mode="rb") as stream:
            while stream.read(1024 * 1024):
                pass


def check_pigz_decompress_exit(path: Path, code: int, msg: str, action: str) -> None:
    """Reject corrupt gzip streams and non-zero trailing garbage while permitting legal zero padding."""
    if code == 0:
        try:
            validate_frame(path, "tar.gz")
        except ValueError as exc:
            raise gzip.BadGzipFile(f"invalid tar.gz frame {action} {path}: {exc}") from exc
        return
    if "trailing junk" in msg.lower():
        _verify_gzip_zero_padding_only(path)
        return
    raise gzip.BadGzipFile(f"pigz exited {code} {action} {path}: {msg}")


def attach_tar_report(source: Path, output: Path, root: Path, report_files: list[Path], threads: int) -> str:
    prefix = f"{root.name}/report/"
    pigz = shutil.which("pigz")
    decompress_threads = _default_decompress_threads(threads)

    def populate(destination):
        if pigz is not None:
            if not source.exists():
                raise FileNotFoundError(source)
            with tempfile.TemporaryFile() as errors:
                proc = subprocess.Popen(
                    [pigz, "-dc", "-v", "-p", str(decompress_threads), str(source)],
                    stdout=subprocess.PIPE,
                    stderr=errors,
                )
                try:
                    with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
                        _copy_tar_members(archive, destination, source, prefix)
                    while proc.stdout.read(1024 * 1024):
                        pass
                    proc.stdout.close()
                    code = proc.wait()
                    errors.seek(0)
                    msg = errors.read(8192).decode(errors="replace").strip()
                    check_pigz_decompress_exit(source, code, msg, "decompressing")
                except BaseException as exc:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()
                    if isinstance(exc, (tarfile.ReadError, EOFError)):
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            _terminate_process(proc)
                        if proc.returncode and proc.returncode > 0:
                            errors.seek(0)
                            msg = errors.read(8192).decode(errors="replace").strip()
                            raise gzip.BadGzipFile(
                                f"pigz exited {proc.returncode} decompressing {source}: {msg}"
                            ) from exc
                    else:
                        _terminate_process(proc)
                    raise
                finally:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()
        else:
            with gzip.GzipFile(source, "rb") as stream:
                with tarfile.open(fileobj=stream, mode="r|") as archive:
                    _copy_tar_members(archive, destination, source, prefix)
                while stream.read(1024 * 1024):
                    pass
        for path in report_files:
            destination.add(path, arcname=prefix + path.relative_to(workspace_join(root, "report")).as_posix())

    return _write_tar_gz(output, threads, populate)


class _DigestReader:
    """Hash compressed bytes in the order gzip consumes them (no seek/replay)."""
    def __init__(self, raw):
        self.raw = raw
        self.sha = hashlib.sha256()

    def read(self, size=-1):
        data = self.raw.read(size)
        self.sha.update(data)
        return data


def validate_tar_archive(path: Path, required: set[str], threads: int | None = None) -> str:
    pigz = shutil.which("pigz")
    if pigz is None:
        with path.open("rb") as raw:
            reader = _DigestReader(raw)
            with gzip.GzipFile(fileobj=reader, mode="rb") as stream:
                _validate_tar_members(stream, required)
            return reader.sha.hexdigest()

    decompress_threads = _default_decompress_threads(threads)
    sha = hashlib.sha256()
    cancel = threading.Event()
    with path.open("rb") as raw, tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            [pigz, "-dc", "-v", "-p", str(decompress_threads)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
        )

        def feed() -> None:
            broken = False
            try:
                while not cancel.is_set():
                    chunk = raw.read(1024 * 1024)
                    if not chunk:
                        break
                    sha.update(chunk)
                    if not broken:
                        try:
                            proc.stdin.write(chunk)
                        except BrokenPipeError:
                            broken = True
            finally:
                with contextlib.suppress(OSError):
                    proc.stdin.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            feeder = pool.submit(feed)
            try:
                _validate_tar_members(proc.stdout, required)
                proc.stdout.close()
                feeder.result()
                code = proc.wait()
                errors.seek(0)
                msg = errors.read(8192).decode(errors="replace").strip()
                check_pigz_decompress_exit(path, code, msg, "validating")
            except BaseException as exc:
                cancel.set()
                with contextlib.suppress(OSError):
                    proc.stdout.close()
                if isinstance(exc, (tarfile.ReadError, EOFError)):
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        _terminate_process(proc)
                else:
                    _terminate_process(proc)
                try:
                    feeder.result()
                except Exception:
                    pass
                if isinstance(exc, (tarfile.ReadError, EOFError)) and proc.returncode and proc.returncode > 0:
                    errors.seek(0)
                    msg = errors.read(8192).decode(errors="replace").strip()
                    raise gzip.BadGzipFile(f"pigz exited {proc.returncode} validating {path}: {msg}") from exc
                raise
            finally:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
    return sha.hexdigest()


def _validate_tar_members(stream, required):
    # Drain gzip through its trailer as well as reading every tar member.
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        names = set()
        for member in archive:
            if member.name in names:
                raise ValueError(f"duplicate delivery member: {member.name}")
            names.add(member.name)
            if member.isfile():
                with archive.extractfile(member) as content:
                    while content.read(1024 * 1024):
                        pass
        if not required.issubset(names):
            raise ValueError(f"delivery archive is missing embedded report members: {required - names}")
    while stream.read(1024 * 1024):
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["path", "staging-path", "publish-staging", "create", "protocol", "publish-project"]
    )
    parser.add_argument("--server-dir", type=Path, required=True)
    parser.add_argument("--kind", choices=["full", "light"], required=True)
    parser.add_argument("--staging", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.action == "protocol":
        print("project" if WorkspaceLayout.detect(args.server_dir).project_delivery else "legacy")
    elif args.action == "publish-project":
        from project_delivery_publish import publish_standalone
        for artifact in publish_standalone(args.server_dir):
            print(artifact["path"])
    elif args.action == "path":
        print(delivery_path(args.server_dir, args.kind))
    elif args.action == "staging-path":
        print(delivery_staging_path(args.server_dir, args.kind))
    elif args.action == "publish-staging":
        if args.staging is None:
            parser.error("publish-staging requires --staging")
        print(publish_delivery_staging(args.server_dir, args.kind, args.staging))
    else:
        if args.staging is None or args.output is None:
            parser.error("create requires --staging and --output")
        format_name, threads = archive_options(args.server_dir)
        print(f"Compressing {format_name}: threads={threads if format_name == 'tar.gz' else 1}", flush=True)
        create_archive(args.staging, args.output, format_name, threads)


if __name__ == "__main__":
    main()
