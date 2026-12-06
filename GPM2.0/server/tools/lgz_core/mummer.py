from __future__ import annotations

import os
import sys
import time
import shlex
import signal
import tempfile
import subprocess
from contextvars import ContextVar
from pathlib import Path
from threading import Event

from .common import fail
from . import mummer_attempt

# Bound only inside a MemoryGate worker. Other run_logged callers need no meter.
active_group_observer = ContextVar('mummer_active_group_observer', default=None)


def command_identity(identity: dict[str, str]) -> dict[str, str]:
    return {
        **({"minimap_filter": identity["minimap_filter"]} if "minimap_filter" in identity else {}),
        "resolved": identity["resolved"],
        "sha256": identity["sha256"],
        "version": identity["version"],
    }


def mummer_parameters(
    threads: int,
    *,
    min_cluster: int = 1_000,
    min_match: int = 100,
    min_alignment: int = 10_000,
) -> dict[str, object]:
    return {
        "nucmer": {
            # Full original-source contexts can be identical across donors.
            # Reference-unique seeds would silently erase all such evidence.
            "anchor_mode": "maxmatch",
            "min_cluster": min_cluster,
            "min_match": min_match,
            "batch": 500_000_000,
            "threads": threads,
        },
        "delta_filter": {"reference_best": True, "min_alignment": min_alignment},
        "show_coords": {"reference_sorted": True, "include_lengths": True},
    }


def is_header_only_mummer_delta(path: Path) -> bool:
    """Return whether *path* is a valid MUMmer header with no alignments.

    MUMmer 4.0.1 ``delta-filter`` rejects this valid zero-hit result because it
    requires the byte after the two-line header to be ``>`` instead of also
    accepting EOF.  Only recognize the exact zero-hit shape here; malformed
    non-empty bodies must still reach ``delta-filter`` and fail closed.
    """
    with path.open("rb") as handle:
        source_header = handle.readline().strip()
        format_header = handle.readline().strip()
        body_has_content = any(line.strip() for line in handle)
    return (
        bool(source_header)
        and format_header in {b"NUCMER", b"PROMER"}
        and not body_has_content
    )


def write_skipped_command_logs(
    command: list[str],
    command_path: Path,
    stdout_path: Path,
    stderr_path: Path,
    reason: str,
) -> None:
    command_path.write_text(
        f"skipped: {reason}\nwould run: {shlex.join(command)}\n",
        encoding="utf-8",
        newline="",
    )
    stdout_path.write_text(f"skipped: {reason}\n", encoding="utf-8", newline="")
    stderr_path.write_text("", encoding="utf-8", newline="")


def run_logged(
    command: list[str],
    cwd: Path,
    command_path: Path,
    stdout_path: Path,
    stderr_path: Path,
    stdout_redirect: Path | None = None,
    cancel_event: Event | None = None,
) -> int | None:
    peak = None
    def execute(stdout_handle, stderr_handle) -> int:
        nonlocal peak
        if cancel_event is not None and cancel_event.is_set():
            fail("MUMmer partition cancelled")
        attempt = mummer_attempt.current.get()
        if attempt is not None:
            code, peak = attempt.execute(command, cwd, stdout_handle, stderr_handle, cancel_event)
            return code
        if sys.platform.startswith('linux') and hasattr(os, 'wait4'):
            # A direct wait4 also charges the huge Python coordinator's RSS at
            # fork/exec. Measure the unchanged argv from a small, fresh parent.
            with tempfile.TemporaryFile() as meter:
                worker = subprocess.Popen(
                    [sys.executable, '-I', '-S', str(Path(__file__).with_name('mummer_rss.py')),
                     str(meter.fileno()), *command], cwd=cwd, stdout=stdout_handle,
                    stderr=stderr_handle, pass_fds=(meter.fileno(),), start_new_session=True)
                observer = active_group_observer.get()
                try:
                    if observer is not None:
                        observer(worker.pid)
                    while worker.poll() is None:
                        if cancel_event is None:
                            worker.wait()
                        elif cancel_event.wait(0.05):
                            fail('MUMmer partition cancelled')
                    if worker.returncode:
                        return worker.returncode
                    meter.seek(0)
                    returncode, peak = map(int, meter.read().split())
                    return returncode
                except BaseException:
                    try:
                        os.killpg(worker.pid, signal.SIGTERM)
                        try:
                            worker.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            os.killpg(worker.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    worker.wait()
                    raise
                finally:
                    if observer is not None:
                        observer(None)
        process = subprocess.Popen(
            command, cwd=cwd, stdout=stdout_handle, stderr=stderr_handle
        )
        try:
            if hasattr(os, 'wait4'):
                while True:
                    pid, status, usage = os.wait4(process.pid, os.WNOHANG)
                    if pid:
                        process.returncode = os.waitstatus_to_exitcode(status)
                        peak = usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
                        return process.returncode
                    if cancel_event is None:
                        time.sleep(0.05)
                    elif cancel_event.wait(0.05):
                        fail('MUMmer partition cancelled')
            while True:
                try:
                    return process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    if cancel_event is not None and cancel_event.is_set():
                        fail("MUMmer partition cancelled")
        except BaseException:
            process.kill()
            process.wait()
            raise

    command_path.write_text(shlex.join(command) + "\n", encoding="utf-8", newline="")
    with stderr_path.open("w", encoding="utf-8", newline="") as stderr_handle:
        if stdout_redirect is None:
            with stdout_path.open("w", encoding="utf-8", newline="") as stdout_handle:
                returncode = execute(stdout_handle, stderr_handle)
        else:
            stdout_path.write_text("redirected to " + stdout_redirect.name + "\n", encoding="utf-8")
            with stdout_redirect.open("w", encoding="utf-8", newline="") as output_handle:
                returncode = execute(output_handle, stderr_handle)
    if returncode != 0:
        try:
            stderr_tail = stderr_path.read_text(
                encoding="utf-8", errors="replace"
            ).strip()[-2000:]
        except OSError:
            stderr_tail = ""
        stderr_detail = f"; stderr_tail={stderr_tail!r}" if stderr_tail else ""
        fail(
            f"command failed with exit code {returncode}; "
            f"command={command_path}, stderr={stderr_path}{stderr_detail}"
        )
    return peak

def decode_mummer_line(raw, path, line_number, stage, chromosome, chromosome_length,
                       members_by_record, donor_lengths, windows=None):
    line = raw.rstrip("\r\n")
    stripped = line.strip()
    if (
        not stripped
        or (stripped.startswith("/") and any(tag.startswith("/") for tag in stripped.split()[1:]))
        or stripped == "NUCMER"
        or " ".join(stripped.split()) == "[S1] [E1] | [S2] [E2] | [LEN 1] [LEN 2] | [% IDY] | [LEN R] [LEN Q] | [TAGS]"
        or set(stripped) == {"="}
    ):
        return None
    fields = [value for value in stripped.split() if value != "|"]
    if len(fields) != 11:
        fail(f"invalid MUMmer coords row at {path}:{line_number}")
    try:
        ref_start, ref_end, query_start, query_end = map(int, fields[:4])
        ref_aligned, query_aligned = map(int, fields[4:6])
        identity = float(fields[6])
        ref_length, query_length = map(int, fields[7:9])
    except ValueError:
        fail(f"non-numeric MUMmer coords row at {path}:{line_number}")
    ref_record, query_record = fields[-2:]
    if ref_record not in members_by_record:
        fail(f"MUMmer coords references unknown D0 member at {path}:{line_number}")
    window = windows.get(query_record) if windows is not None else None
    if (windows is not None and window is None) or (windows is None and query_record != chromosome):
        fail(f"MUMmer coords query is not {chromosome} at {path}:{line_number}")
    if ref_length != donor_lengths[ref_record] or query_length != (window["end"] - window["start"] + 1 if window else chromosome_length):
        fail(f"MUMmer coords length columns disagree with FASTA at {path}:{line_number}")
    if not (
        1 <= min(ref_start, ref_end) <= max(ref_start, ref_end) <= ref_length
        and 1 <= min(query_start, query_end) <= max(query_start, query_end) <= query_length
        and ref_aligned >= 1
        and query_aligned >= 1
        and 0 <= identity <= 100
    ):
        fail(f"MUMmer coords has invalid coordinates at {path}:{line_number}")
    member = members_by_record[ref_record]
    orientation = "+" if (ref_end - ref_start) * (query_end - query_start) >= 0 else "-"
    start, end = (window['start'], window['end']) if window else (1, chromosome_length)
    query_start += start - 1
    query_end += start - 1
    return {
        "stage": stage,
        "chr": chromosome,
        "line_number": line_number,
        "member_id": member["member_id"],
        "source_dataset": member["dataset_name"],
        "source_contig": member["contig_name"],
        "ref_record": ref_record,
        "ref_start": ref_start,
        "ref_end": ref_end,
        "ref_min": min(ref_start, ref_end),
        "ref_max": max(ref_start, ref_end),
        "query_start": query_start,
        "query_end": query_end,
        "query_min": min(query_start, query_end),
        "query_max": max(query_start, query_end),
        "orientation": orientation,
        "identity": identity / 100.0,
        "ref_aligned": ref_aligned,
        "query_aligned": query_aligned,
        "ref_length": ref_length,
        "query_length": chromosome_length,
        "raw_query_kind": "gap_windows" if window else "full",
        "window_name": query_record if window else "", "window_start": start, "window_end": end,
        "synthetic_edge_left": start > 1 and min(query_start, query_end) <= start,
        "synthetic_edge_right": end < chromosome_length and max(query_start, query_end) >= end,
        "raw_line": line,
    }


def iter_mummer_coords(path, stage, chromosome, chromosome_length, members_by_record, donor_lengths, windows=None):
    with path.open(encoding="utf-8") as handle:
        for number, raw in enumerate(handle, 1):
            row = decode_mummer_line(raw, path, number, stage, chromosome, chromosome_length,
                                     members_by_record, donor_lengths, windows)
            if row is not None:
                yield row


def parse_mummer_window_coords(path, stage, chromosome, chromosome_length, members_by_record, donor_lengths, windows):
    return list(iter_mummer_coords(path, stage, chromosome, chromosome_length, members_by_record, donor_lengths, windows))


def parse_mummer_coords(path, stage, chromosome, chromosome_length, members_by_record, donor_lengths):
    return parse_mummer_window_coords(path, stage, chromosome, chromosome_length, members_by_record, donor_lengths, None)
