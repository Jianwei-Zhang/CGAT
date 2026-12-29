"""Nominate bridges from original molecules, never from a composed draft.

Coordinates in the evidence are zero-based half-open, including on reverse hits.
The reference of a PAF is the set of original gap-facing windows.
"""

from contextlib import contextmanager
import ctypes
import difflib
import errno
import hashlib
import heapq
import inspect
import json
import math
import os
import queue
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

MAX_REPEAT_CLIP = 20000
MAX_NEGATIVE_GAP_OVERLAP = 25000
REPEAT_BOUNDARY_BP = 1000
REPEAT_TOP_KMER_FRAC = 0.60
REPEAT_COSINE_FLOOR = 0.85
# Cap minimap2 mid_occ on short (50 kb) wings so pure-satellite flanks cannot
# escalate quantile(1-f) to the default 500 ceiling and livelock chaining.
WING_MINIMIZER_BOUNDS = "40,50"
# Conservative upper pre-check before live single-part target index verification.
SINGLE_PART_TARGET_MAX_BASES = 4_000_000_000
QUERY_CHUNK_MIN_THREADS = 4
QUERY_CHUNK_MIN_BASES = 2_000_000
QUERY_CHUNK_MAX_READ_POOL_BYTES = 512 * 1024 * 1024
QUERY_CHUNK_READ_MIN_MEAN_BP = 50_000
QUERY_CHUNK_READ_MAX_CHUNKS = 8
QUERY_CHUNK_MAX_CHUNKS = 36
_CHUNK_WORKER_RAM = 4 * 1024**3
# Pass-1 dual-flank nominations per (gap, strand) per read library. External
# contigs are uncapped; independent one-sided HOR nominations remain additive.
MAX_DUAL_CANDIDATES_PER_GAP_STRAND = 512
# Per-(gap, side) deterministic Top-N cap on single-sided near-gap overhang reads.
MAX_ONE_SIDE_STRONG_PER_WING = 128
EDGE_RESCUE = "gap_edge_segdup_rescue"
EDGE_WINDOW = 8000
MAX_EDGE_READS = 128
# Per-gap Pass-1 wing-hitting polishing hint cap (collected at zero extra minimap2 cost).
MAX_POLISH_CANDIDATES_PER_GAP = 120
# Separate from the bridge/edge and wing hint budgets: this limits only
# additional polish recruitment, not which reads can win a bridge.
MAX_POLISH_STAGE1_PER_GAP = 256
# Minimum recruited polishing reads before falling back from candidate-first to full residual pool.
MIN_POLISH_RECRUIT_READS = 30
# Pool binding: full SHA-256 up to 16 MiB (<20 ms); sampled head+mid+tail+stat above 16 MiB (<5 ms).
_POOL_FULL_SHA_MAX_BYTES = 16 * 1024 * 1024
_POOL_SAMPLE_CHUNK_BYTES = 64 * 1024
_FASTA_SCAN_CHUNK_BYTES = 8 * 1024 * 1024
SCRATCH_SAFETY_MARGIN_BYTES = 64 * 1024 * 1024
_BROKER_MAX_LINE = 65536
_LINUX = sys.platform.startswith("linux")
_CIGAR_RE = re.compile(r"(\d+)([=XID])")
_IDX_PART_RE = re.compile(r"loaded/built the index for (\d+) target sequence\(s\)")
_CMD_I_OPT_RE = re.compile(r"(?:^|\s)-I\s*([0-9]+(?:\.[0-9]+)?[kKmMgG]?)(?:\s|$)")
_MM2_VERSION_RE = re.compile(r"^\d+\.\d+-r\d+(?:[-.\w]*)?$")
_MM2_BASENAME_RE = re.compile(r"^minimap2(?:[._-].*)?$")
_INTERPRETER_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|pypy\d*|sh|dash|bash|zsh|ksh|csh|tcsh|perl\d*|ruby\d*|node|nodejs|env|awk|gawk|mawk|lua\d*|rscript)$",
    re.IGNORECASE,
)
_SAFE_MM2_F_NUM_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+)$")
_MM2_BINARY_IDENTITY_CACHE = {}
_MACH_O_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}
_EXEC_GATE = (
    "import os,sys\n"
    "fd=int(sys.argv[1])\n"
    "chunks=[]\n"
    "while True:\n"
    "    b=os.read(fd,4096)\n"
    "    if not b: break\n"
    "    chunks.append(b)\n"
    "os.close(fd)\n"
    "data=b''.join(chunks).decode('utf-8')\n"
    "if not data.startswith('GO:'): sys.exit(125)\n"
    "cpu=data[3:]\n"
    "sent=sys.argv[2]\n"
    "argv=[cpu if t==sent else t for t in sys.argv[3:]]\n"
    "try:\n"
    "    os.execvp(argv[0], argv)\n"
    "except FileNotFoundError:\n"
    "    sys.exit(127)\n"
    "except PermissionError:\n"
    "    sys.exit(126)\n"
)


class BrokerUnavailableError(RuntimeError):
    """Raised when CGAT_RESOURCE_BROKER is configured but unavailable or denies a lease."""


class _CancelledError(RuntimeError):
    """Internal signal raised when a sibling failure cancels concurrent work."""


class _CancelToken:
    """Thread-safe cancellation signal shared across libraries, waves, broker polling, and children."""

    def __init__(self, parent=None):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks = []
        if parent is not None:
            parent.add_callback(self.cancel)
            if parent.is_set():
                self._event.set()

    def is_set(self):
        return self._event.is_set()

    def wait(self, timeout):
        return self._event.wait(timeout)

    def add_callback(self, fn):
        call_now = False
        with self._lock:
            if self._event.is_set():
                call_now = True
            else:
                self._callbacks.append(fn)
        if call_now:
            try:
                fn()
            except Exception:
                pass

    def remove_callback(self, fn):
        with self._lock:
            try:
                self._callbacks.remove(fn)
            except ValueError:
                pass

    def cancel(self):
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            cbs = list(self._callbacks)
            self._callbacks.clear()
        for fn in cbs:
            try:
                fn()
            except Exception:
                pass


def _unique_attempt_id(label):
    return f"{label}.{os.getpid()}.{uuid.uuid4().hex[:12]}"


def _proc_start_ticks(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
        rparen = stat.rfind(b")")
        if rparen < 0:
            return None
        fields = stat[rparen + 2 :].split()
        return fields[19].decode("ascii") if len(fields) > 19 else None
    except OSError:
        return None


def _pgid_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _kill_process_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _terminate_and_reap_group(proc, *, grace_seconds=0.15):
    """Bounded TERM -> KILL -> reap for a standalone session-leader process group."""
    pgid = proc.pid
    _kill_process_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None and _pgid_gone(pgid):
            return
        time.sleep(0.01)
    _kill_process_group(pgid, signal.SIGKILL)
    try:
        proc.wait(timeout=3.0)
    except (subprocess.TimeoutExpired, OSError):
        pass
    end = time.monotonic() + 2.0
    while not _pgid_gone(pgid) and time.monotonic() < end:
        _kill_process_group(pgid, signal.SIGKILL)
        time.sleep(0.01)


def _wait_process(proc):
    """Wait for a child process and return (returncode, observed_peak_bytes_or_none)."""
    if hasattr(os, "wait4"):
        try:
            _, status, rusage = os.wait4(proc.pid, 0)
            if os.WIFSIGNALED(status):
                rc_code = -os.WTERMSIG(status)
            else:
                rc_code = os.WEXITSTATUS(status)
            proc.returncode = rc_code
            rss_mult = 1 if sys.platform == "darwin" else 1024
            peak = int(rusage.ru_maxrss) * rss_mult if getattr(rusage, "ru_maxrss", 0) else None
            return rc_code, peak
        except (ChildProcessError, OSError):
            pass
    return proc.wait(), None


def _encode_json_line(payload):
    return (json.dumps(payload, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


def _read_json_line(stream, *, max_line=_BROKER_MAX_LINE):
    line = stream.readline(max_line + 1)
    if not line or not line.endswith(b"\n") or len(line) > max_line:
        raise BrokerUnavailableError("Incomplete or oversized broker response")
    try:
        resp = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerUnavailableError("Resource broker returned invalid JSON") from exc
    if not isinstance(resp, dict):
        raise BrokerUnavailableError("Resource broker returned non-object response")
    return resp


def _read_raw_json_line(sock, *, max_line=_BROKER_MAX_LINE):
    """Read one newline-delimited JSON object directly from a raw socket without prefetching past '\\n'."""
    buf = bytearray()
    while True:
        ch = sock.recv(1)
        if not ch:
            raise BrokerUnavailableError("Incomplete or oversized broker response")
        buf.extend(ch)
        if max_line is not None and len(buf) > max_line:
            raise BrokerUnavailableError("Incomplete or oversized broker response")
        if ch == b"\n":
            break
    try:
        resp = json.loads(bytes(buf).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerUnavailableError("Resource broker returned invalid JSON") from exc
    if not isinstance(resp, dict):
        raise BrokerUnavailableError("Resource broker returned non-object response")
    return resp


def _validate_grant(resp, *, min_cpu, desired_cpu, req_peak_bytes):
    lease_id = resp.get("lease_id")
    if not isinstance(lease_id, str) or not lease_id.strip():
        raise BrokerUnavailableError("Resource broker grant missing valid lease_id")
    cpu = resp.get("cpu")
    if type(cpu) is not int or not (min_cpu <= cpu <= desired_cpu):
        raise BrokerUnavailableError(
            f"Resource broker grant cpu={cpu!r} out of bounds [{min_cpu}, {desired_cpu}]"
        )
    peak = resp.get("peak_bytes")
    min_peak = max(1, int(req_peak_bytes))
    if type(peak) is not int or peak < min_peak:
        raise BrokerUnavailableError(
            f"Resource broker grant peak_bytes={peak!r} below requested {min_peak}"
        )
    epoch = resp.get("epoch")
    if type(epoch) is not int or epoch < 0:
        raise BrokerUnavailableError("Resource broker grant missing valid epoch")
    expires = resp.get("expires_mono")
    if (
        type(expires) not in (int, float)
        or not math.isfinite(expires)
        or expires <= time.monotonic()
    ):
        raise BrokerUnavailableError("Resource broker grant missing or expired expires_mono")
    source = resp.get("source")
    if not isinstance(source, str) or not source.strip():
        raise BrokerUnavailableError("Resource broker grant missing valid source")
    headroom = resp.get("headroom_bytes")
    if type(headroom) is not int or headroom < 0:
        raise BrokerUnavailableError("Resource broker grant missing or invalid headroom_bytes")
    return resp


@contextmanager
def _watch_exit(pid):
    """Observe child exit without reaping (keeping PID pinned until descendants drain)."""
    if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        yield lambda: os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    else:
        with select.kqueue() as kq:
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXIT,
            )
            kq.control([event], 0, 0)
            yield lambda: bool(kq.control([], 1, 0))


def _thread_children_pids():
    try:
        text = Path("/proc/thread-self/children").read_text().strip()
    except OSError:
        return []
    return [int(tok) for tok in text.split() if tok.isdecimal()]


def _drain_guardian_group(pgid, *, timeout=5.0):
    """Kill and reap every child adopted by this private subreaper until pgid is provably gone."""
    end = time.monotonic() + timeout
    while True:
        if _LINUX:
            try:
                got, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                if _pgid_gone(pgid):
                    return
                _kill_process_group(pgid, signal.SIGKILL)
            else:
                if got:
                    continue
                _kill_process_group(pgid, signal.SIGKILL)
                for pid in _thread_children_pids():
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
        elif _pgid_gone(pgid):
            return
        else:
            _kill_process_group(pgid, signal.SIGKILL)
        if time.monotonic() >= end:
            raise BrokerUnavailableError("process group did not drain")
        time.sleep(0.01)


def _poll_control_state(control, caller_pid, *, timeout=0.0):
    """Non-buffering check on guardian control socket. Returns None, 'cancel', or 'disconnect'."""
    if caller_pid is not None and os.getppid() != caller_pid:
        return "disconnect"
    if control is None:
        return None
    ready, _, _ = select.select([control], [], [], max(0.0, float(timeout)))
    if not ready:
        if caller_pid is not None and os.getppid() != caller_pid:
            return "disconnect"
        return None
    sig_byte = control.recv(1)
    if sig_byte == b"C":
        return "cancel"
    return "disconnect"


class _BrokerClient:
    """Compact stdlib-only Unix-socket client for CGAT_RESOURCE_BROKER (fail-closed)."""

    def __init__(self, socket_path, token, scope):
        self.socket_path = str(socket_path)
        self.token = str(token)
        self.scope = str(scope)

    @classmethod
    def from_env(cls, env=None):
        mapping = os.environ if env is None else env
        if "CGAT_RESOURCE_BROKER" not in mapping:
            return None
        raw_addr = mapping["CGAT_RESOURCE_BROKER"]
        if (
            not isinstance(raw_addr, str)
            or not raw_addr
            or raw_addr != raw_addr.strip()
            or not os.path.isabs(raw_addr)
        ):
            raise BrokerUnavailableError("Invalid CGAT_RESOURCE_BROKER configuration")
        token = mapping.get("CGAT_RESOURCE_TOKEN")
        if not isinstance(token, str) or not token:
            raise BrokerUnavailableError("Missing CGAT_RESOURCE_TOKEN configuration")
        if "CGAT_RESOURCE_SCOPE" in mapping:
            scope = mapping["CGAT_RESOURCE_SCOPE"]
            if not isinstance(scope, str) or not scope.strip() or len(scope) > 512:
                raise BrokerUnavailableError("Invalid CGAT_RESOURCE_SCOPE configuration")
        else:
            scope = "directbridge"
        return cls(raw_addr, token, scope)

    def _rpc(self, payload, *, timeout=15.0):
        wire = _encode_json_line(payload)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(self.socket_path)
                sock.sendall(wire)
                with sock.makefile("rb") as reader:
                    return _read_json_line(reader)
        except BrokerUnavailableError:
            raise
        except OSError as exc:
            raise BrokerUnavailableError(
                f"Resource broker communication failed on {self.socket_path}: {exc}"
            ) from exc

    def prepare(
        self,
        *,
        attempt,
        stage,
        desired_cpu,
        peak_bytes,
        min_cpu=1,
        scratch_bytes=0,
        io_class="cpu_mem",
        retry_class="non_evictable",
        wait_seconds=1.0,
        timeout_seconds=None,
        poll_interval=0.1,
        cancel=None,
    ):
        """Acquire a broker preparation ticket if supported; returns ('ready', prep_id) or ('unsupported_op', None)."""
        min_c = max(1, int(min_cpu))
        des_c = max(min_c, int(desired_cpu))
        req_peak = max(1, int(peak_bytes))
        deadline = (time.monotonic() + float(timeout_seconds)) if timeout_seconds is not None else None
        req = {
            "op": "prepare",
            "token": self.token,
            "scope": self.scope,
            "attempt": str(attempt),
            "stage": str(stage),
            "min_cpu": min_c,
            "desired_cpu": des_c,
            "peak_bytes": req_peak,
            "scratch_bytes": max(0, int(scratch_bytes)),
            "io_class": str(io_class),
            "retry_class": str(retry_class),
            "wait_seconds": float(wait_seconds),
        }
        while True:
            if cancel is not None and cancel.is_set():
                raise _CancelledError("Broker prepare polling cancelled by sibling failure")
            resp = self._rpc(req)
            status = resp.get("status")
            if status == "ready":
                prep_id = resp.get("prep_id")
                if not isinstance(prep_id, str) or not prep_id.strip():
                    raise BrokerUnavailableError("Resource broker prepare returned invalid prep_id")
                return "ready", prep_id
            if status == "queued":
                if deadline is not None and time.monotonic() >= deadline:
                    raise BrokerUnavailableError(
                        f"Resource broker timed out waiting for prepare ({resp.get('reason', 'queued')})"
                    )
                retry_raw = resp.get("retry_after", poll_interval)
                if type(retry_raw) not in (int, float) or not math.isfinite(retry_raw) or retry_raw < 0:
                    raise BrokerUnavailableError("Resource broker returned invalid retry_after")
                sleep_s = min(5.0, max(0.01, float(retry_raw)))
                if deadline is not None:
                    sleep_s = min(sleep_s, max(0.0, deadline - time.monotonic()))
                if cancel is not None:
                    if cancel.wait(sleep_s):
                        raise _CancelledError("Broker prepare polling cancelled by sibling failure")
                else:
                    time.sleep(sleep_s)
                continue
            reason = resp.get("reason") or status or "unknown"
            if reason in ("unknown_op", "unknown op", "unsupported_op"):
                return "unsupported_op", None
            detail = resp.get("detail")
            suffix = f" ({detail})" if detail else ""
            raise BrokerUnavailableError(f"Resource broker prepare {status or 'error'}: {reason}{suffix}")

    def release_prepare(self, prep_id):
        resp = self._rpc(
            {
                "op": "release_prepare",
                "token": self.token,
                "prep_id": str(prep_id),
            }
        )
        if resp.get("status") != "ok":
            raise BrokerUnavailableError(
                f"Resource broker rejected release_prepare: {resp.get('reason', resp.get('status'))}"
            )

    def acquire(
        self,
        *,
        attempt,
        stage,
        desired_cpu,
        peak_bytes,
        min_cpu=1,
        scratch_bytes=0,
        io_class="cpu_mem",
        retry_class="non_evictable",
        wait_seconds=0.0,
        timeout_seconds=None,
        poll_interval=0.25,
        cancel=None,
        control_sock=None,
        caller_pid=None,
        raw_grant_out=None,
        ready_group=None,
        prep_id=None,
    ):
        min_c = max(1, int(min_cpu))
        des_c = max(min_c, int(desired_cpu))
        req_peak = max(1, int(peak_bytes))
        deadline = (time.monotonic() + float(timeout_seconds)) if timeout_seconds is not None else None
        req = {
            "op": "request",
            "token": self.token,
            "scope": self.scope,
            "attempt": str(attempt),
            "stage": str(stage),
            "min_cpu": min_c,
            "desired_cpu": des_c,
            "peak_bytes": req_peak,
            "scratch_bytes": max(0, int(scratch_bytes)),
            "io_class": str(io_class),
            "retry_class": str(retry_class),
            "wait_seconds": float(wait_seconds),
        }
        if ready_group is not None:
            req["ready_group"] = dict(ready_group)
        if prep_id is not None:
            req["prep_id"] = str(prep_id)
        while True:
            if cancel is not None and cancel.is_set():
                raise _CancelledError("Broker lease polling cancelled by sibling failure")
            ctl_state = _poll_control_state(control_sock, caller_pid, timeout=0.0)
            if ctl_state == "cancel":
                raise _CancelledError("Broker lease polling cancelled by sibling failure")
            if ctl_state == "disconnect":
                raise BrokerUnavailableError("caller disconnected before launch")
            resp = self._rpc(req)
            status = resp.get("status")
            if status == "grant":
                if raw_grant_out is not None:
                    raw_grant_out["resp"] = resp
                return _validate_grant(resp, min_cpu=min_c, desired_cpu=des_c, req_peak_bytes=req_peak)
            if status == "queued":
                if deadline is not None and time.monotonic() >= deadline:
                    raise BrokerUnavailableError(
                        f"Resource broker timed out waiting for lease ({resp.get('reason', 'queued')})"
                    )
                retry_raw = resp.get("retry_after", poll_interval)
                if type(retry_raw) not in (int, float) or not math.isfinite(retry_raw) or retry_raw < 0:
                    raise BrokerUnavailableError("Resource broker returned invalid retry_after")
                sleep_s = min(5.0, max(0.01, float(retry_raw)))
                if deadline is not None:
                    sleep_s = min(sleep_s, max(0.0, deadline - time.monotonic()))
                if control_sock is not None:
                    ctl_state = _poll_control_state(control_sock, caller_pid, timeout=sleep_s)
                    if ctl_state == "cancel":
                        raise _CancelledError("Broker lease polling cancelled by sibling failure")
                    if ctl_state == "disconnect":
                        raise BrokerUnavailableError("caller disconnected before launch")
                elif cancel is not None:
                    if cancel.wait(sleep_s):
                        raise _CancelledError("Broker lease polling cancelled by sibling failure")
                else:
                    time.sleep(sleep_s)
                continue
            reason = resp.get("reason") or status or "unknown"
            detail = resp.get("detail")
            suffix = f" ({detail})" if detail else ""
            raise BrokerUnavailableError(f"Resource broker {status or 'error'}: {reason}{suffix}")

    def started(self, lease_id, *, pid, pgid, start_ticks=None):
        resp = self._rpc(
            {
                "op": "started",
                "token": self.token,
                "lease_id": lease_id,
                "pid": int(pid),
                "pgid": int(pgid),
                "start_ticks": start_ticks,
            }
        )
        if resp.get("status") != "ok":
            raise BrokerUnavailableError(
                f"Resource broker rejected started notification: {resp.get('reason', resp.get('status'))}"
            )

    def status(self, *, lease_id=None):
        payload = {"op": "status", "token": self.token}
        if lease_id is not None:
            payload["lease_id"] = lease_id
        resp = self._rpc(payload)
        if resp.get("status") != "ok":
            raise BrokerUnavailableError(
                f"Resource broker rejected status query: {resp.get('reason', resp.get('status'))}"
            )
        return resp

    def cancel_scope(self, *, disconnected=False):
        payload = {"op": "cancel", "token": self.token, "scope": self.scope}
        if disconnected:
            payload["disconnected"] = True
        resp = self._rpc(payload)
        if resp.get("status") != "ok":
            raise BrokerUnavailableError(
                f"Resource broker rejected cancel: {resp.get('reason', resp.get('status'))}"
            )

    def finished(self, lease_id, *, exit_status="ok", observed_peak_bytes=None):
        resp = self._rpc(
            {
                "op": "finished",
                "token": self.token,
                "lease_id": lease_id,
                "exit_status": str(exit_status),
                "observed_peak_bytes": observed_peak_bytes,
            }
        )
        if resp.get("status") != "ok":
            raise BrokerUnavailableError(
                f"Resource broker rejected finished notification: {resp.get('reason', resp.get('status'))}"
            )

    def finished_prepared(
        self,
        *,
        prep_id,
        attempt,
        stage,
        pid,
        pgid,
        start_ticks=None,
        exit_status="undelivered_grant",
        observed_peak_bytes=None,
    ):
        """Reconcile an undelivered ready_group grant using its preparation ticket after verified exit."""
        resp = self._rpc(
            {
                "op": "finished",
                "token": self.token,
                "scope": self.scope,
                "prep_id": str(prep_id),
                "attempt": str(attempt),
                "stage": str(stage),
                "pid": int(pid),
                "pgid": int(pgid),
                "start_ticks": start_ticks,
                "exit_status": str(exit_status),
                "observed_peak_bytes": observed_peak_bytes,
            }
        )
        if resp.get("status") != "ok":
            raise BrokerUnavailableError(
                f"Resource broker rejected prepared finished reconciliation: {resp.get('reason', resp.get('status'))}"
            )

    def run_supervised(
        self,
        argv_builder,
        *,
        attempt,
        stage,
        desired_cpu,
        peak_bytes,
        stdout_path,
        scratch_bytes=0,
        stderr_path=None,
        cancel=None,
    ):
        if cancel is not None and cancel.is_set():
            raise _CancelledError("Supervised task cancelled before lease acquisition")
        # Build command template with a sentinel so the guardian can pre-spawn the gated
        # session leader BEFORE acquiring a lease and substitute granted_cpu via the gate pipe.
        cpu_sentinel = "__CGAT_GRANTED_CPU__"
        cmd_template = [os.fsdecode(v) for v in argv_builder(cpu_sentinel)]
        out_fh = Path(stdout_path).open("wb")
        err_fh = Path(stderr_path).open("wb") if stderr_path is not None else None
        try:
            attempt_id = _unique_attempt_id(attempt)
            min_cpu = 1
            des_cpu = max(1, int(desired_cpu))
            req_peak = max(1, int(peak_bytes))
            req_scratch = max(0, int(scratch_bytes))
            prep_id = None
            if _LINUX:
                prep_mode, prep_id = self.prepare(
                    attempt=attempt_id,
                    stage=str(stage),
                    min_cpu=min_cpu,
                    desired_cpu=des_cpu,
                    peak_bytes=req_peak,
                    scratch_bytes=req_scratch,
                    cancel=cancel,
                )
                if prep_mode != "ready":
                    prep_id = None
            try:
                parent_sock, child_sock = socket.socketpair()
            except BaseException:
                if prep_id is not None:
                    try:
                        self.release_prepare(prep_id)
                    except BrokerUnavailableError:
                        pass
                raise
            gproc = None
            cancel_sent = threading.Event()
            guardian_succeeded = False

            def _signal_guardian_cancel():
                if not cancel_sent.is_set():
                    cancel_sent.set()
                    try:
                        parent_sock.sendall(b"C")
                    except OSError:
                        pass

            with parent_sock, child_sock:
                try:
                    gproc = subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            os.path.abspath(__file__),
                            "--broker-guardian",
                            str(child_sock.fileno()),
                        ],
                        pass_fds=(child_sock.fileno(),),
                        start_new_session=True,
                        stdout=out_fh,
                        stderr=err_fh,
                    )
                except BaseException:
                    if prep_id is not None:
                        try:
                            self.release_prepare(prep_id)
                        except BrokerUnavailableError:
                            pass
                    raise
                child_sock.close()
                try:
                    spec_payload = {
                        "address": self.socket_path,
                        "token": self.token,
                        "scope": self.scope,
                        "attempt": attempt_id,
                        "stage": str(stage),
                        "min_cpu": min_cpu,
                        "desired_cpu": des_cpu,
                        "peak_bytes": req_peak,
                        "scratch_bytes": req_scratch,
                        "caller_pid": os.getpid(),
                        "cmd_template": cmd_template,
                        "cpu_sentinel": cpu_sentinel,
                    }
                    if prep_id is not None:
                        spec_payload["prep_id"] = prep_id
                    parent_sock.sendall(_encode_json_line(spec_payload))
                    if cancel is not None:
                        cancel.add_callback(_signal_guardian_cancel)
                    result = _read_raw_json_line(parent_sock)
                    guardian_succeeded = not result.get("cancelled") and "error" not in result
                except BrokerUnavailableError:
                    raise
                except OSError as exc:
                    raise BrokerUnavailableError("Lost broker process supervisor") from exc
                finally:
                    if cancel is not None:
                        cancel.remove_callback(_signal_guardian_cancel)
                    parent_sock.close()
                    try:
                        gproc.wait(timeout=15.0)
                    except subprocess.TimeoutExpired as exc:
                        _terminate_and_reap_group(gproc)
                        raise BrokerUnavailableError("Broker supervisor drain timed out") from exc
                    finally:
                        # Only withdraw an uncommitted preparation after proving the guardian exited.
                        if prep_id is not None and not guardian_succeeded and gproc.poll() is not None:
                            try:
                                self.release_prepare(prep_id)
                            except BrokerUnavailableError:
                                pass
            if result.get("cancelled"):
                raise _CancelledError("Broker-supervised task cancelled by sibling failure")
            if "error" in result:
                raise BrokerUnavailableError(result["error"])
            rc_code = result.get("returncode")
            grant = result.get("grant")
            if type(rc_code) is not int or not isinstance(grant, dict):
                raise BrokerUnavailableError("Supervisor returned malformed result")
            final_cmd = [str(grant["cpu"]) if tok == cpu_sentinel else tok for tok in cmd_template]
            if rc_code != 0:
                raise subprocess.CalledProcessError(rc_code, final_cmd)
            return rc_code, grant
        finally:
            out_fh.close()
            if err_fh is not None:
                err_fh.close()


def _run_broker_guardian(control, spec):
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if _LINUX:
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
            raise BrokerUnavailableError("subreaper unavailable")
    client = _BrokerClient(spec["address"], spec["token"], spec["scope"])
    caller_pid = int(spec["caller_pid"])
    prep_id = spec.get("prep_id")

    # Honor any cancellation that arrived immediately after spec before spawning or acquiring.
    ctl_state = _poll_control_state(control, caller_pid, timeout=0.0)
    if ctl_state == "cancel":
        return {"cancelled": True}
    if ctl_state == "disconnect":
        raise BrokerUnavailableError("caller disconnected before launch")

    # Pre-spawn the gated session leader BEFORE broker admission so OS spawn failures
    # (EAGAIN/EMFILE/RLIMIT_NPROC) can NEVER strand a granted lease, and its kernel identity
    # can be bound atomically via ready_group at admission time.
    sentinel = spec["cpu_sentinel"]
    cmd_template = list(spec["cmd_template"])
    reader, writer = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", _EXEC_GATE, str(reader), sentinel, *cmd_template],
            start_new_session=True,
            pass_fds=(reader,),
        )
    except BaseException:
        os.close(writer)
        raise
    finally:
        os.close(reader)

    writer_open = True
    grant = None
    lease_id = None
    started_ok = False
    started_attempted = False
    rejected_grant_lid = None
    undelivered_ready_group = False
    ready_group = None
    ticks = None
    leader_done = False
    sibling_cancelled = False
    broker_cancelled = False
    caller_disconnected = False
    primary_err = None
    observed_peak = None
    rc_code = 1
    raw_grant_box = {}

    try:
        ticks = _proc_start_ticks(proc.pid) if _LINUX else None
        if prep_id is not None and ticks is not None:
            ready_group = {"pid": proc.pid, "pgid": proc.pid, "start_ticks": ticks}
        with _watch_exit(proc.pid) as exited:
            try:
                grant = client.acquire(
                    attempt=spec["attempt"],
                    stage=spec["stage"],
                    min_cpu=spec["min_cpu"],
                    desired_cpu=spec["desired_cpu"],
                    peak_bytes=spec["peak_bytes"],
                    scratch_bytes=spec["scratch_bytes"],
                    control_sock=control,
                    caller_pid=caller_pid,
                    raw_grant_out=raw_grant_box,
                    ready_group=ready_group,
                    prep_id=prep_id if ready_group is not None else None,
                )
            except _CancelledError:
                sibling_cancelled = True
                return {"cancelled": True}
            except BrokerUnavailableError:
                raw_resp = raw_grant_box.get("resp")
                if isinstance(raw_resp, dict):
                    cand_lid = raw_resp.get("lease_id")
                    if isinstance(cand_lid, str) and cand_lid.strip():
                        rejected_grant_lid = cand_lid
                elif ready_group is not None:
                    undelivered_ready_group = True
                raise

            lease_id = grant["lease_id"]
            if ready_group is not None:
                # Broker atomically bound ready_group & recorded started at admission time.
                started_attempted = True
                started_ok = True
                st = client.status(lease_id=lease_id)
                if st.get("cancelled"):
                    broker_cancelled = True
                    raise BrokerUnavailableError("attempt cancelled")
            else:
                started_attempted = True
                client.started(lease_id, pid=proc.pid, pgid=proc.pid, start_ticks=ticks)
                started_ok = True

            # Final cancellation check right BEFORE releasing the pre-exec gate.
            ctl_state = _poll_control_state(control, caller_pid, timeout=0.0)
            if ctl_state == "cancel":
                sibling_cancelled = True
                return {"cancelled": True}
            if ctl_state == "disconnect":
                caller_disconnected = True
                try:
                    client.cancel_scope(disconnected=True)
                except BrokerUnavailableError:
                    pass
                raise BrokerUnavailableError("caller disconnected")

            # Open pre-exec gate with the validated granted CPU count.
            os.write(writer, f"GO:{grant['cpu']}".encode("utf-8"))
            os.close(writer)
            writer_open = False

            next_status_check = time.monotonic() + 0.1
            while True:
                ctl_state = _poll_control_state(control, caller_pid, timeout=0.05)
                if ctl_state == "cancel":
                    sibling_cancelled = True
                    break
                if ctl_state == "disconnect":
                    caller_disconnected = True
                    try:
                        client.cancel_scope(disconnected=True)
                    except BrokerUnavailableError:
                        pass
                    raise BrokerUnavailableError("caller disconnected")
                now = time.monotonic()
                if now >= next_status_check:
                    next_status_check = now + 0.15
                    st = client.status(lease_id=lease_id)
                    if st.get("cancelled"):
                        broker_cancelled = True
                        raise BrokerUnavailableError("attempt cancelled")
                if exited():
                    leader_done = True
                    break
    except BaseException as exc:
        primary_err = exc
        raise
    finally:
        # If a malformed grant included a lease_id on the non-ready_group path, bind the
        # pre-spawned (un-exec'd) leader best-effort before draining so exit-proof brokers
        # can cleanly retire the reservation. (ready_group already bound it at admission.)
        if rejected_grant_lid is not None and not started_attempted and ready_group is None:
            try:
                cur_ticks = ticks if ticks is not None else (_proc_start_ticks(proc.pid) if _LINUX else None)
                client.started(rejected_grant_lid, pid=proc.pid, pgid=proc.pid, start_ticks=cur_ticks)
            except BrokerUnavailableError:
                pass
        if writer_open:
            try:
                os.close(writer)
            except OSError:
                pass
        # Bounded TERM -> KILL across process group and any adopted descendants.
        need_kill = (not leader_done) or (_LINUX and len(_thread_children_pids()) > 1)
        if need_kill:
            _kill_process_group(proc.pid, signal.SIGTERM)
            if _LINUX:
                for cpid in _thread_children_pids():
                    if cpid != proc.pid:
                        try:
                            os.kill(cpid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
            grace_end = time.monotonic() + 0.15
            while time.monotonic() < grace_end:
                if _LINUX:
                    others = [cpid for cpid in _thread_children_pids() if cpid != proc.pid]
                    for cpid in others:
                        try:
                            os.waitpid(cpid, os.WNOHANG)
                        except ChildProcessError:
                            pass
                    if not [cpid for cpid in _thread_children_pids() if cpid != proc.pid] and (
                        leader_done or bool(os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                    ):
                        break
                elif proc.poll() is not None and _pgid_gone(proc.pid):
                    break
                time.sleep(0.01)
            _kill_process_group(proc.pid, signal.SIGKILL)
            if _LINUX:
                for cpid in _thread_children_pids():
                    if cpid != proc.pid:
                        try:
                            os.kill(cpid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
        rc_code, observed_peak = _wait_process(proc)
        _drain_guardian_group(proc.pid)

        if sibling_cancelled or broker_cancelled or caller_disconnected:
            exit_status = "cancelled"
        elif started_ok and leader_done and rc_code == 0 and primary_err is None:
            exit_status = "ok"
        elif rc_code != 0:
            exit_status = f"exit_{rc_code}"
        else:
            exit_status = "error"

        if started_ok and lease_id is not None:
            # Never suppress finished rejection when started was acknowledged.
            client.finished(
                lease_id,
                exit_status=exit_status,
                observed_peak_bytes=observed_peak,
            )
        elif (started_attempted and lease_id is not None) or rejected_grant_lid is not None:
            retire_lid = lease_id or rejected_grant_lid
            retire_status = "rejected_grant" if rejected_grant_lid is not None else exit_status
            try:
                client.finished(
                    retire_lid,
                    exit_status=retire_status,
                    observed_peak_bytes=observed_peak,
                )
            except BrokerUnavailableError:
                pass
        elif undelivered_ready_group and prep_id is not None:
            # Reconcile an undelivered ready_group grant after verified exit of the pre-bound group.
            try:
                client.finished_prepared(
                    prep_id=prep_id,
                    attempt=spec["attempt"],
                    stage=spec["stage"],
                    pid=proc.pid,
                    pgid=proc.pid,
                    start_ticks=ticks,
                    exit_status="undelivered_grant",
                    observed_peak_bytes=observed_peak,
                )
            except BrokerUnavailableError:
                pass

    return {"returncode": rc_code, "cancelled": sibling_cancelled, "grant": grant}


def _broker_guardian_main(fd):
    with socket.socket(fileno=fd) as control:
        try:
            spec = _read_raw_json_line(control, max_line=None)
            result = _run_broker_guardian(control, spec)
        except Exception as exc:
            result = {
                "error": str(exc) if isinstance(exc, BrokerUnavailableError) else f"{type(exc).__name__}: {exc}"
            }
        try:
            control.sendall(_encode_json_line(result))
        except OSError:
            pass


def _run_standalone_guardian(control, spec):
    """Parent-death-aware private subreaper for standalone (non-broker) subprocesses."""
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    caller_pid = int(spec["caller_pid"])
    argv = list(spec["argv"])
    term_requested = threading.Event()

    def _on_term(_signum, _frame):
        term_requested.set()

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    if _LINUX:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
        libc.prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER

    if term_requested.is_set() or os.getppid() != caller_pid:
        return {"cancelled": True, "returncode": -signal.SIGTERM}
    ctl_state = _poll_control_state(control, caller_pid, timeout=0.0)
    if ctl_state is not None:
        return {"cancelled": True, "returncode": -signal.SIGTERM}

    proc = subprocess.Popen(argv, start_new_session=True)
    leader_done = False
    cancelled = False
    rc_code = 1
    try:
        with _watch_exit(proc.pid) as exited:
            while True:
                if term_requested.is_set() or os.getppid() != caller_pid:
                    cancelled = True
                    break
                ctl_state = _poll_control_state(control, caller_pid, timeout=0.03)
                if ctl_state is not None:
                    cancelled = True
                    break
                if exited():
                    leader_done = True
                    break
    finally:
        need_kill = (not leader_done) or (_LINUX and len(_thread_children_pids()) > 1)
        if need_kill:
            _kill_process_group(proc.pid, signal.SIGTERM)
            if _LINUX:
                for cpid in _thread_children_pids():
                    if cpid != proc.pid:
                        try:
                            os.kill(cpid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
            grace_end = time.monotonic() + 0.15
            while time.monotonic() < grace_end:
                if _LINUX:
                    others = [cpid for cpid in _thread_children_pids() if cpid != proc.pid]
                    for cpid in others:
                        try:
                            os.waitpid(cpid, os.WNOHANG)
                        except ChildProcessError:
                            pass
                    if not [cpid for cpid in _thread_children_pids() if cpid != proc.pid] and (
                        leader_done or bool(os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
                    ):
                        break
                elif proc.poll() is not None and _pgid_gone(proc.pid):
                    break
                time.sleep(0.01)
            _kill_process_group(proc.pid, signal.SIGKILL)
            if _LINUX:
                for cpid in _thread_children_pids():
                    if cpid != proc.pid:
                        try:
                            os.kill(cpid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
        rc_code, _ = _wait_process(proc)
        try:
            _drain_guardian_group(proc.pid)
        except BrokerUnavailableError:
            pass
    return {"returncode": rc_code, "cancelled": cancelled}


def _standalone_guardian_main(fd):
    with socket.socket(fileno=fd) as control:
        try:
            spec = _read_raw_json_line(control, max_line=None)
            result = _run_standalone_guardian(control, spec)
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            control.sendall(_encode_json_line(result))
        except OSError:
            pass


def _split_threads(total_threads, slots):
    """Partition total_threads into `min(slots, total_threads)` positive shares summing to total_threads."""
    total = max(1, int(total_threads))
    n = max(1, min(int(slots), total))
    base, rem = divmod(total, n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def _stat_file_bytes(path):
    """Fail-closed file byte size query (never silently returns 0 on stat error)."""
    return int(Path(path).stat().st_size)


def _available_scratch_bytes(path):
    st = os.statvfs(str(path))
    return int(st.f_bavail) * int(st.f_frsize)


class _ScratchBudget:
    """Thread-safe per-device scratch reservation ledger preventing concurrent library overcommit."""

    def __init__(self):
        self._cond = threading.Condition()
        self._reserved = defaultdict(int)

    def _dev(self, path):
        return os.stat(str(path)).st_dev

    def try_reserve(self, path, amount, *, margin=0):
        amount = max(0, int(amount))
        margin = max(0, int(margin))
        dev = self._dev(path)
        with self._cond:
            avail = _available_scratch_bytes(path)
            if avail - self._reserved[dev] < amount + margin:
                return None
            self._reserved[dev] += amount
            return (dev, amount)

    def reserve_blocking(self, path, amount, *, cancel=None):
        """Reserve `amount` bytes on `path`'s device.

        Serializes concurrent waves/libraries if another active reservation holds space that
        will release enough room; fails immediately with ENOSPC if `amount` cannot fit alone.
        """
        amount = max(0, int(amount))
        dev = self._dev(path)

        def _wake():
            with self._cond:
                self._cond.notify_all()

        if cancel is not None:
            cancel.add_callback(_wake)
        try:
            with self._cond:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise _CancelledError("Scratch reservation cancelled by sibling failure")
                    avail = _available_scratch_bytes(path)
                    reserved = self._reserved[dev]
                    if avail - reserved >= amount:
                        self._reserved[dev] += amount
                        return (dev, amount)
                    if reserved == 0:
                        raise OSError(
                            errno.ENOSPC,
                            f"Insufficient scratch space in {path}: need {amount} bytes, available {avail} bytes",
                        )
                    self._cond.wait(timeout=0.05)
        finally:
            if cancel is not None:
                cancel.remove_callback(_wake)

    def reserved_bytes(self, path):
        dev = self._dev(path)
        with self._cond:
            return int(self._reserved[dev])

    def release(self, token):
        if token is None:
            return
        dev, amount = token
        with self._cond:
            self._reserved[dev] = max(0, self._reserved[dev] - amount)
            self._cond.notify_all()


_SCRATCH_BUDGET = _ScratchBudget()


def _estimate_library_peak_scratch_bytes(platform, pool_path, wings):
    """Conservative worst-case peak working set (wings + screen PAF + dual.fa + Pass-2 PAFs + Pass-2B) for one library."""
    pool_bytes = _stat_file_bytes(pool_path)
    wing_bytes = 2 * sum(len(l) + len(r) + 32 for l, r in wings.values())
    p1_est = max(1024 * 1024, int(pool_bytes * 0.15))
    n_p2 = 4 if platform == "ont" else 2
    p2_est = n_p2 * max(1024 * 1024, int(pool_bytes * 0.35))
    hor_est = 2 * max(1024 * 1024, int(pool_bytes * 0.35)) + pool_bytes + wing_bytes
    return wing_bytes + max(p1_est, pool_bytes + p2_est, hor_est)


def _minimap2_memory_costs(target_path, query_path, extra_args):
    """Return fixed and per-thread bytes for both local admission and broker requests."""
    t_size = _stat_file_bytes(target_path)
    q_size = _stat_file_bytes(query_path)
    has_cigar = ("-c" in extra_args) or ("--eqx" in extra_args)
    base_bytes = 256 * 1024 * 1024
    index_bytes = t_size * 12
    query_batch_bytes = min(q_size, 512 * 1024 * 1024) * 3
    return base_bytes + index_bytes + query_batch_bytes, (96 if has_cigar else 48) << 20


def _estimate_minimap2_peak_bytes(target_path, query_path, cpu=1, *, extra_args=()):
    fixed, per_thread = _minimap2_memory_costs(target_path, query_path, extra_args)
    return fixed + max(1, int(cpu)) * per_thread


def _cgroup_reclaimable_bytes(stat_path, *, v2):
    """Conservatively estimate clean unmapped file cache reclaimable inside a cgroup."""
    try:
        if not stat_path.is_file():
            return 0
        stats = {}
        for line in stat_path.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    stats[parts[0]] = int(parts[1])
                except ValueError:
                    continue
        if v2:
            file_lru = stats.get("inactive_file", 0) + stats.get("active_file", 0)
            non_reclaim = stats.get("file_mapped", 0) + stats.get("file_dirty", 0) + stats.get("file_writeback", 0)
        else:
            inactive = stats.get("total_inactive_file", stats.get("inactive_file", 0))
            active = stats.get("total_active_file", stats.get("active_file", 0))
            mapped = stats.get("total_mapped_file", stats.get("mapped_file", 0))
            dirty = stats.get("total_dirty", stats.get("dirty", 0))
            writeback = stats.get("total_writeback", stats.get("writeback", 0))
            file_lru = inactive + active
            non_reclaim = mapped + dirty + writeback
        return max(0, file_lru - non_reclaim)
    except OSError:
        return 0


def _declared_memory_cap_bytes(env=None):
    """Tightest exported allocation ceiling, not a measurement of unused RAM."""
    env = os.environ if env is None else env

    def positive(key):
        value = str(env.get(key, "")).strip()
        return int(value) if re.fullmatch(r"[0-9]{1,20}", value) else 0

    explicit = []
    for key in ("GPM_JOB_MEMORY_LIMIT_BYTES", "GPM_REFINEMENT_MEMORY_BYTES"):
        if key in env:
            val = positive(key)
            if not val:
                return 0  # Never silently bypass a broken explicit override.
            explicit.append(val)
    # LSF sites can change the default bsub -M unit (KB).
    lsf_units = {
        "KB": 1 << 10,
        "MB": 1 << 20,
        "GB": 1 << 30,
        "TB": 1 << 40,
        "PB": 1 << 50,
        "EB": 1 << 60,
    }
    lsf_mem = positive("LSB_DJOB_MEMLIMIT")
    lsf_cap = 0
    if lsf_mem:
        lsf_unit = (str(env.get("LSF_UNIT_FOR_LIMITS", "")).strip() or "KB").upper()
        if lsf_unit not in lsf_units:
            return 0  # Fail closed when a declared LSF limit has an unknown unit.
        lsf_cap = lsf_mem * lsf_units[lsf_unit]
    slurm_mem_per_cpu = positive("SLURM_MEM_PER_CPU")
    slurm_per_cpu_cap = (
        (slurm_mem_per_cpu * (positive("SLURM_CPUS_ON_NODE") or 1)) << 20
        if slurm_mem_per_cpu
        else 0
    )
    caps = (
        *explicit,
        positive("PBS_JOB_MEMORY_LIMIT_BYTES"),
        positive("SGE_JOB_MEMORY_LIMIT_BYTES"),
        positive("SLURM_MEM_PER_NODE") << 20,
        slurm_per_cpu_cap,
        lsf_cap,
    )
    return min((cap for cap in caps if cap), default=None)


def _cgroup_headroom(group, *, v2):
    """Return None for an absent, inaccessible or unlimited controller, not corrupt data."""
    def counter(text):
        if not text.isascii() or not text.isdecimal():
            raise ValueError("invalid cgroup memory counter")
        return int(text)

    limit = group / ("memory.max" if v2 else "memory.limit_in_bytes")
    usage = group / ("memory.current" if v2 else "memory.usage_in_bytes")
    try:
        if not limit.is_file():
            return None
        value = limit.read_text().strip()
    except OSError as exc:
        # A scheduler may hide just one ancestor. Still probe the other levels.
        if isinstance(exc, (PermissionError, FileNotFoundError)) or exc.errno in (
            errno.EACCES, errno.EPERM, errno.ENOENT
        ):
            return None
        raise
    if value == "max":
        return None
    limit_val = counter(value)
    if limit_val >= 1 << 60:
        return None
    try:
        used_text = usage.read_text().strip()
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
            return None
        raise
    used_val = counter(used_text)
    reclaimable = min(used_val, _cgroup_reclaimable_bytes(group / "memory.stat", v2=v2))
    return limit_val - max(0, used_val - reclaimable)


def _available_memory_bytes():
    """Linux MemAvailable, bounded by declared caps and readable cgroup ancestors."""
    try:
        meminfo = Path("/proc/meminfo").read_text().splitlines()
        free = next(int(row.split()[1]) * 1024 for row in meminfo if row.startswith("MemAvailable:"))
    except (OSError, ValueError, StopIteration, IndexError):
        return 0  # no speculative parallelism without a memory estimate
    cap = _declared_memory_cap_bytes()
    if cap is not None:
        free = min(free, cap)
    try:
        cgroup_rows = Path("/proc/self/cgroup").read_text().splitlines()
    except FileNotFoundError:
        return max(0, free)
    except OSError:
        return 0
    try:
        for row in cgroup_rows:
            _, controllers, name = row.split(":", 2)
            root = Path("/sys/fs/cgroup")
            v2 = not controllers
            if v2:
                roots = [root]
            elif "memory" in controllers.split(","):
                roots = [root / "memory"]
                if "," in controllers and "/" not in controllers and ".." not in controllers:
                    roots.append(root / controllers)
            else:
                continue
            for group in roots:
                for component in ("", *Path(name).parts[1:]):
                    if component == "..":
                        break
                    group /= component
                    headroom = _cgroup_headroom(group, v2=v2)
                    if headroom is not None:
                        free = min(free, headroom)
        return max(0, free)
    except (OSError, ValueError, IndexError):
        return 0  # fail closed if an active cgroup memory limit cannot be parsed


_chunk_ram_cond = threading.Condition()
_chunk_ram_reserved = 0


def _reserve_chunk_workers(jobs, budget, cancel, *, parallel=True):
    """Atomically reserve a CPU split and its RAM, leaving 20% for other work."""
    global _chunk_ram_reserved
    cap = min(len(jobs), QUERY_CHUNK_MAX_CHUNKS, max(1, budget // 2)) if parallel else 1
    # Any job can take any slot. Bound both costs across the wave, including
    # mixed CIGAR/non-CIGAR jobs, without re-statting inputs while waiting.
    costs = [
        _minimap2_memory_costs(target, query, extra)
        for _, target, query, _, _, extra in jobs
    ]
    fixed = max(base for base, _ in costs)
    per_thread = max(rate for _, rate in costs)
    minimum = max(_CHUNK_WORKER_RAM, fixed + per_thread)

    def _wake():
        with _chunk_ram_cond:
            _chunk_ram_cond.notify_all()

    if cancel is not None:
        cancel.add_callback(_wake)
    try:
        with _chunk_ram_cond:
            while True:
                if cancel is not None and cancel.is_set():
                    raise _CancelledError("Wave cancelled while waiting for memory")
                available = _available_memory_bytes() * 4 // 5 - _chunk_ram_reserved
                if available >= minimum or not _chunk_ram_reserved:
                    # Prefer independent processes, then fill the admitted slots
                    # with as many threads as their memory envelopes permit.
                    workers = max(1, min(cap, available // minimum))
                    if available < minimum:
                        # Preserve serial progress without speculative extra threads.
                        cpus = [1]
                    else:
                        per_slot = (available // workers - fixed) // per_thread
                        cpus = _split_threads(min(budget, workers * per_slot), workers)
                    reservation = sum(max(_CHUNK_WORKER_RAM, fixed + cpu * per_thread) for cpu in cpus)
                    _chunk_ram_reserved += reservation
                    return cpus, reservation
                _chunk_ram_cond.wait(timeout=0.1)
    finally:
        if cancel is not None:
            cancel.remove_callback(_wake)


def _release_chunk_workers(reservation):
    global _chunk_ram_reserved
    with _chunk_ram_cond:
        _chunk_ram_reserved -= reservation
        _chunk_ram_cond.notify_all()


def _estimate_minimap2_scratch_bytes(target_path, query_path, *, extra_args=(), include_merge=False):
    """Conservative nonzero scratch estimate for owned PAF output (plus merge retention when chunked)."""
    _ = _stat_file_bytes(target_path)
    q_size = _stat_file_bytes(query_path)
    has_cigar = ("-c" in extra_args) or ("--eqx" in extra_args)
    paf_est = max(1024 * 1024, int(q_size * (0.35 if has_cigar else 0.15)))
    return paf_est * 2 if include_merge else paf_est


def _estimate_chunk_staging_scratch_bytes(query_bytes, *, n_outputs, n_chunks, has_cigar=False):
    """Total scratch required to materialize whole-record chunks plus concurrent chunk & merged PAFs."""
    chunk_copies = int(query_bytes * 1.05) + 4096
    # Account for the per-job PAF floor even when most bins are small.
    paf_per_output = (n_chunks * 1024 * 1024 + int(query_bytes * (0.35 if has_cigar else 0.15))) * 2
    return chunk_copies + paf_per_output * max(1, int(n_outputs))


def _run_standalone_process(cmd, *, stdout_path, stderr_path=None, cancel=None):
    """Run a standalone command under a parent-death-aware guardian so driver SIGTERM/SIGKILL never orphans mappers."""
    if cancel is not None and cancel.is_set():
        raise _CancelledError("Standalone command cancelled before launch")
    out_fh = Path(stdout_path).open("wb")
    err_fh = Path(stderr_path).open("wb") if stderr_path is not None else None
    try:
        parent_sock, child_sock = socket.socketpair()
        gproc = None
        cancel_sent = threading.Event()

        def _signal_cancel():
            if not cancel_sent.is_set():
                cancel_sent.set()
                try:
                    parent_sock.sendall(b"C")
                except OSError:
                    pass

        with parent_sock, child_sock:
            # Launch guardian in its own session (start_new_session=True) so driver process-group
            # SIGKILL does NOT kill the guardian before it can drain the mapper. Linux
            # PR_SET_PDEATHSIG(SIGTERM) + control-socket EOF + os.getppid() polling all fire
            # immediately on driver SIGTERM, direct driver SIGKILL, and driver-group SIGKILL.
            gproc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    os.path.abspath(__file__),
                    "--standalone-guardian",
                    str(child_sock.fileno()),
                ],
                pass_fds=(child_sock.fileno(),),
                start_new_session=True,
                stdout=out_fh,
                stderr=err_fh,
            )
            child_sock.close()
            try:
                parent_sock.sendall(
                    _encode_json_line(
                        {
                            "caller_pid": os.getpid(),
                            "argv": [os.fsdecode(v) for v in cmd],
                        }
                    )
                )
                if cancel is not None:
                    cancel.add_callback(_signal_cancel)
                result = _read_raw_json_line(parent_sock)
            except (BrokerUnavailableError, OSError):
                if cancel is not None and cancel.is_set():
                    raise _CancelledError("Standalone command cancelled by sibling failure")
                raise
            finally:
                if cancel is not None:
                    cancel.remove_callback(_signal_cancel)
                parent_sock.close()
                try:
                    gproc.wait(timeout=15.0)
                except subprocess.TimeoutExpired:
                    _kill_process_group(gproc.pid, signal.SIGKILL)
                    try:
                        gproc.kill()
                        gproc.wait(timeout=3.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
        if result.get("cancelled") and cancel is not None and cancel.is_set():
            raise _CancelledError("Standalone command cancelled by sibling failure")
        if "error" in result:
            raise RuntimeError(result["error"])
        rc_code = result.get("returncode")
        if type(rc_code) is not int:
            raise RuntimeError("Standalone guardian returned malformed returncode")
        if rc_code != 0:
            if cancel is not None and cancel.is_set():
                raise _CancelledError("Standalone command cancelled by sibling failure")
            raise subprocess.CalledProcessError(rc_code, cmd)
    finally:
        out_fh.close()
        if err_fh is not None:
            err_fh.close()


def _parse_mm2_num(token):
    s = str(token).strip()
    if not s:
        return None
    mult = 1
    if s[-1] in "kKmMgG":
        mult = {"k": 10**3, "m": 10**6, "g": 10**9}[s[-1].lower()]
        s = s[:-1]
    try:
        val = float(s) * mult
    except ValueError:
        return None
    return int(val) if math.isfinite(val) and val > 0 else None


def _is_native_binary_head(head):
    return head.startswith(b"\x7fELF") or head[:4] in _MACH_O_MAGICS


def _is_verified_minimap2_binary(path):
    """Positively identify a real native minimap2 binary (ELF/Mach-O + minimap2 basename + --version)."""
    try:
        raw_path = Path(path)
        if not raw_path.exists():
            return False
        resolved = raw_path.resolve()
        st = resolved.stat()
        cache_key = (str(resolved), raw_path.name, st.st_mtime_ns, st.st_size)
        cached = _MM2_BINARY_IDENTITY_CACHE.get(cache_key)
        if cached is not None:
            return cached
        for name in (raw_path.name, resolved.name):
            if _INTERPRETER_RE.match(name):
                _MM2_BINARY_IDENTITY_CACHE[cache_key] = False
                return False
        if not _MM2_BASENAME_RE.match(resolved.name):
            _MM2_BINARY_IDENTITY_CACHE[cache_key] = False
            return False
        head = resolved.read_bytes()[:4]
        if not _is_native_binary_head(head):
            _MM2_BINARY_IDENTITY_CACHE[cache_key] = False
            return False
        proc = subprocess.run(
            [str(resolved), "--version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        ver = (proc.stdout or "").strip()
        ok = proc.returncode == 0 and bool(_MM2_VERSION_RE.match(ver)) and ("\n" not in ver)
        _MM2_BINARY_IDENTITY_CACHE[cache_key] = ok
        return ok
    except (OSError, subprocess.SubprocessError):
        return False


def _is_safe_static_mm2_args(tokens):
    """Strict allowlist of tested record-independent shim flags (ONLY -f <num> / -f<num>); reject all others."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "-f":
            if i + 1 >= n:
                return False
            val = tokens[i + 1]
            if not _SAFE_MM2_F_NUM_RE.match(val):
                return False
            i += 2
            continue
        if tok.startswith("-f") and len(tok) > 2:
            val = tok[2:]
            if not _SAFE_MM2_F_NUM_RE.match(val):
                return False
            i += 1
            continue
        return False
    return True


def _is_transparent_minimap2_exe(exe_path):
    """Return True only for a positively verified native minimap2 binary or a fully parsed static-flag `exec` shim."""
    try:
        raw_path = Path(exe_path)
        resolved = raw_path.resolve()
        head = resolved.read_bytes()[:4096]
    except OSError:
        return False
    if _is_native_binary_head(head):
        return _is_verified_minimap2_binary(raw_path)
    if not head.startswith(b"#!"):
        return False
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError:
        return False
    raw_lines = text.splitlines()
    if not raw_lines:
        return False
    shebang = raw_lines[0][2:].strip()
    shebang_parts = shebang.split()
    if not shebang_parts:
        return False
    sb_prog = Path(shebang_parts[0]).name
    if sb_prog == "env":
        if len(shebang_parts) < 2 or Path(shebang_parts[1]).name not in ("sh", "bash", "dash"):
            return False
    elif sb_prog not in ("sh", "bash", "dash"):
        return False
    lines = [
        ln.strip()
        for ln in raw_lines[1:]
        if ln.strip() and not ln.strip().startswith("#")
    ]
    # Only accept a single-statement `exec <verified_minimap2> [static flags] "$@"` shell shim
    # with zero control flow, command substitution, positional/script operands, or -I/--split-prefix overrides.
    if len(lines) != 1:
        return False
    stmt = lines[0]
    if not stmt.startswith("exec "):
        return False
    if stmt.endswith('"$@"'):
        prefix = stmt[:-4].rstrip()
    elif stmt.endswith("$@"):
        prefix = stmt[:-2].rstrip()
    else:
        return False
    forbidden = (";", "&&", "||", "|", "`", "$(", ">", "<", "$", "if ", "case ", "for ", "while ", "--split-prefix")
    if any(tok in prefix for tok in forbidden):
        return False
    if _CMD_I_OPT_RE.search(prefix):
        return False
    try:
        parts = shlex.split(prefix)
    except ValueError:
        return False
    if len(parts) < 2 or parts[0] != "exec":
        return False
    target_bin = parts[1]
    if not _is_verified_minimap2_binary(target_bin):
        return False
    return _is_safe_static_mm2_args(parts[2:])


def _verify_single_part_target(
    target_path,
    expected_target_count,
    expected_target_bases,
    preset,
    extra_args,
    tmp_dir,
    *,
    broker=None,
    cancel=None,
):
    """Qualify the actual minimap2 binary/wrapper on this exact target, preset, and pass flags.

    Requires BOTH binary/shim transparency (rejecting conditional or query-dependent scripts)
    AND a live 0-query probe using the exact pass flags (including `-c --eqx` in Pass 2)
    confirming strictly one index part covering all expected target records with no
    `--split-prefix` and no `-I` below 2x target bases.
    """
    if expected_target_count < 1:
        return False
    exe = shutil.which("minimap2")
    if not exe or not _is_transparent_minimap2_exe(exe):
        return False
    empty_q = Path(tmp_dir) / "_single_part_probe_empty.fa"
    if not empty_q.exists():
        empty_q.write_bytes(b"")
    probe_out = Path(tmp_dir) / f"_probe_{preset}_{Path(target_path).stem}_{uuid.uuid4().hex[:8]}.paf"
    probe_err = Path(tmp_dir) / f"_probe_{preset}_{Path(target_path).stem}_{uuid.uuid4().hex[:8]}.err"
    probe_extra = tuple(extra_args)

    def build_cmd(cpu):
        return [
            "minimap2",
            "-x",
            preset,
            "-U",
            WING_MINIMIZER_BOUNDS,
            *probe_extra,
            "-t",
            str(cpu),
            str(target_path),
            str(empty_q),
        ]

    try:
        if broker is not None:
            peak_b = _estimate_minimap2_peak_bytes(target_path, empty_q, 1, extra_args=probe_extra)
            scratch_b = _estimate_minimap2_scratch_bytes(target_path, empty_q, extra_args=probe_extra)
            broker.run_supervised(
                build_cmd,
                attempt=f"directbridge.probe.{preset}.{Path(target_path).stem}",
                stage="minimap2",
                desired_cpu=1,
                peak_bytes=peak_b,
                scratch_bytes=scratch_b,
                stdout_path=probe_out,
                stderr_path=probe_err,
                cancel=cancel,
            )
        else:
            _run_standalone_process(
                build_cmd(1),
                stdout_path=probe_out,
                stderr_path=probe_err,
                cancel=cancel,
            )
        stderr_text = probe_err.read_text(errors="replace")
        if "--split-prefix" in stderr_text:
            return False
        for line in stderr_text.splitlines():
            if "CMD:" in line:
                for m in _CMD_I_OPT_RE.finditer(line):
                    i_val = _parse_mm2_num(m.group(1))
                    if i_val is None or i_val <= expected_target_bases * 2:
                        return False
        part_counts = [int(m) for m in _IDX_PART_RE.findall(stderr_text)]
        return len(part_counts) == 1 and part_counts[0] == expected_target_count
    except (_CancelledError, BrokerUnavailableError):
        raise
    except Exception:
        return False
    finally:
        for p in (probe_out, probe_err):
            try:
                p.unlink()
            except OSError:
                pass


def _run_minimap2_job(job, desired_cpu, broker, *, cancel=None, include_merge=False):
    """Execute one minimap2 command into its owned output PAF file."""
    attempt, target_path, query_path, out_paf, preset, extra_args = job
    peak_bytes = _estimate_minimap2_peak_bytes(target_path, query_path, desired_cpu, extra_args=extra_args)
    if include_merge and (preset == "asm20" or "-c" in extra_args):
        peak_bytes = max(peak_bytes, _CHUNK_WORKER_RAM)
    scratch_bytes = _estimate_minimap2_scratch_bytes(
        target_path, query_path, extra_args=extra_args, include_merge=include_merge
    )

    def build_cmd(cpu):
        return [
            "minimap2",
            "-x",
            preset,
            "-U",
            WING_MINIMIZER_BOUNDS,
            *extra_args,
            "-t",
            str(cpu),
            str(target_path),
            str(query_path),
        ]

    if broker is not None:
        broker.run_supervised(
            build_cmd,
            attempt=attempt,
            stage="minimap2",
            desired_cpu=desired_cpu,
            peak_bytes=peak_bytes,
            scratch_bytes=scratch_bytes,
            stdout_path=out_paf,
            cancel=cancel,
        )
    else:
        _run_standalone_process(build_cmd(desired_cpu), stdout_path=out_paf, cancel=cancel)


def _run_minimap2_wave(
    jobs,
    threads,
    *,
    parallel=True,
    is_chunked=False,
    cancel=None,
    scratch_budget=None,
    pre_reserved=None,
    return_reservation=False,
):
    """Run independent minimap2 jobs concurrently with bounded CPU/scratch and fail-fast cancellation."""
    if not jobs:
        return None if return_reservation else None
    broker = _BrokerClient.from_env()
    budget = max(1, int(threads))
    sb = _SCRATCH_BUDGET if scratch_budget is None else scratch_budget
    # Fail-closed input stat & shared per-device scratch reservation before launching.
    per_job_scratch = [
        _estimate_minimap2_scratch_bytes(
            target_path, query_path, extra_args=extra_args, include_merge=is_chunked
        )
        for _attempt, target_path, query_path, _out_paf, _preset, extra_args in jobs
    ]
    out_dir = Path(jobs[0][3]).parent
    total_scratch = sum(per_job_scratch)
    own_res = None
    if pre_reserved is None:
        own_res = sb.reserve_blocking(out_dir, total_scratch, cancel=cancel)

    succeeded = False
    ram_res = 0
    try:
        avail_after = _available_scratch_bytes(out_dir)
        allow_parallel = parallel and (avail_after >= total_scratch + SCRATCH_SAFETY_MARGIN_BYTES or pre_reserved is not None)

        serial = len(jobs) == 1 or not allow_parallel or budget <= 1
        if is_chunked and any(job[4] == "asm20" or "-c" in job[5] for job in jobs):
            # Even one mapper must fit the per-thread memory envelope.
            slot_cpus, ram_res = _reserve_chunk_workers(jobs, budget, cancel, parallel=not serial)
        elif serial:
            slot_cpus = [budget]
        elif is_chunked:
            # Preserve the ordinary read screen's wider per-process CPU shares.
            cap = budget if budget < 8 else max(2, min(QUERY_CHUNK_READ_MAX_CHUNKS, budget // 4))
            slot_cpus = _split_threads(budget, min(len(jobs), cap))
        else:
            slot_cpus = _split_threads(budget, len(jobs))

        if serial:
            for job in jobs:
                if cancel is not None and cancel.is_set():
                    raise _CancelledError("Wave cancelled by sibling failure")
                _run_minimap2_job(job, slot_cpus[0], broker, cancel=cancel, include_merge=is_chunked)
            succeeded = True
            return own_res if return_reservation else None

        slots = queue.Queue()
        for cpu in slot_cpus:
            slots.put(cpu)

        wave_cancel = _CancelToken(parent=cancel)

        def worker(job):
            if wave_cancel.is_set():
                raise _CancelledError("Wave worker cancelled before start")
            cpu = slots.get()
            try:
                if wave_cancel.is_set():
                    raise _CancelledError("Wave worker cancelled before launch")
                _run_minimap2_job(job, cpu, broker, cancel=wave_cancel, include_merge=is_chunked)
            finally:
                slots.put(cpu)

        with ThreadPoolExecutor(max_workers=len(slot_cpus)) as pool:
            futures = [pool.submit(worker, job) for job in jobs]
            first_err = None
            for fut in as_completed(futures):
                try:
                    fut.result()
                except _CancelledError:
                    continue
                except BaseException as exc:
                    if first_err is None:
                        first_err = exc
                        wave_cancel.cancel()
                        for pending in futures:
                            pending.cancel()
            if first_err is not None:
                raise first_err
            if cancel is not None and cancel.is_set():
                raise _CancelledError("Wave cancelled by parent scope")
        succeeded = True
        return own_res if return_reservation else None
    finally:
        if ram_res:
            _release_chunk_workers(ram_res)
        if own_res is not None and (not return_reservation or not succeeded):
            sb.release(own_res)


def _assign_lpt_bins(lengths, k):
    """Deterministic longest-processing-time-first whole-record bin assignment."""
    loads = [(0, b) for b in range(k)]
    assignment = [0] * len(lengths)
    for orig_idx, seq_len in sorted(enumerate(lengths), key=lambda x: (-x[1], x[0])):
        load, bin_id = loads[0]
        assignment[orig_idx] = bin_id
        heapq.heapreplace(loads, (load + seq_len, bin_id))
    return assignment


def _read_fai_index(fasta_path):
    """If a fresh non-empty .fai exists alongside fasta_path, return (names, lengths, total_bases, name_to_ordinal) or None."""
    src = Path(fasta_path)
    fai = Path(str(src) + ".fai")
    try:
        if not fai.is_file():
            return None
        src_st = src.stat()
        fai_st = fai.stat()
        if fai_st.st_size == 0 or fai_st.st_mtime_ns < src_st.st_mtime_ns:
            return None
        names = []
        lengths = []
        name_to_ordinal = {}
        total_bases = 0
        with fai.open("r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) < 2 or not parts[0]:
                    return None
                name = parts[0]
                if name in name_to_ordinal:
                    return None
                seq_len = int(parts[1])
                if seq_len < 0:
                    return None
                name_to_ordinal[name] = len(names)
                names.append(name)
                lengths.append(seq_len)
                total_bases += seq_len
        if not names:
            return None
        return names, lengths, total_bases, name_to_ordinal
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _plan_whole_record_chunks_from_fasta(
    fasta_path,
    *,
    max_chunks,
    min_bases,
    tmp_dir,
    prefix,
    max_file_bytes=None,
    min_mean_bp=0,
    n_outputs=2,
    has_cigar=False,
    scratch_budget=None,
    _allow_fai=True,
):
    """Stream-split a query FASTA into K disjoint whole-record chunk FASTAs.

    Never slices a record. Uses a fresh .fai index for 1-pass chunking when available,
    validating every record ID and base length during the single copy pass and falling
    back cleanly to the non-.fai planner on any mismatch.
    """
    if max_chunks < 2:
        return None
    src = Path(fasta_path)
    size = _stat_file_bytes(src)
    if size == 0 or size < min_bases:
        return None
    if max_file_bytes is not None and size > max_file_bytes:
        return None

    sb = _SCRATCH_BUDGET if scratch_budget is None else scratch_budget
    staging_bytes = _estimate_chunk_staging_scratch_bytes(
        size, n_outputs=n_outputs, n_chunks=max_chunks, has_cigar=has_cigar,
    )
    res_token = sb.try_reserve(tmp_dir, staging_bytes, margin=SCRATCH_SAFETY_MARGIN_BYTES)
    if res_token is None:
        return None

    kept = False
    retry_without_fai = False
    chunk_paths = []
    try:
        fai_plan = _read_fai_index(src) if _allow_fai else None
        used_fai = fai_plan is not None
        if used_fai:
            names, lengths, total_bases, name_to_ordinal = fai_plan
        else:
            names = []
            lengths = []
            name_to_ordinal = {}
            total_bases = 0
            with src.open("rb") as stream:
                line = stream.readline()
                while line:
                    if not line.startswith(b">"):
                        raise ValueError("Invalid bridge FASTA header")
                    name = line[1:].split()[0].decode()
                    if name in name_to_ordinal:
                        return None
                    name_to_ordinal[name] = len(names)
                    seq_len = 0
                    line = stream.readline()
                    while line and not line.startswith(b">"):
                        seq_len += len(line.strip())
                        line = stream.readline()
                    names.append(name)
                    lengths.append(seq_len)
                    total_bases += seq_len

        n_records = len(names)
        if n_records < 2 or total_bases < min_bases:
            return None
        if min_mean_bp > 0 and (total_bases / n_records) < min_mean_bp:
            return None

        k = min(int(max_chunks), n_records)
        assignment = _assign_lpt_bins(lengths, k)
        chunk_paths = [Path(tmp_dir) / f"{prefix}_c{i}.fa" for i in range(k)]
        handles = [p.open("wb") for p in chunk_paths]
        needs_nl = [False] * k
        try:
            rec_idx = -1
            cur_bin = -1
            cur_seq_len = 0
            with src.open("rb") as stream:
                for line in stream:
                    if line.startswith(b">"):
                        if used_fai and rec_idx >= 0 and cur_seq_len != lengths[rec_idx]:
                            retry_without_fai = True
                            break
                        rec_idx += 1
                        if rec_idx >= n_records:
                            if used_fai:
                                retry_without_fai = True
                                break
                            return None
                        if used_fai:
                            header_parts = line[1:].split()
                            try:
                                rec_name = header_parts[0].decode() if header_parts else ""
                            except UnicodeDecodeError:
                                rec_name = ""
                            if rec_name != names[rec_idx]:
                                retry_without_fai = True
                                break
                            cur_seq_len = 0
                        cur_bin = assignment[rec_idx]
                        if needs_nl[cur_bin]:
                            handles[cur_bin].write(b"\n")
                    else:
                        if cur_bin < 0:
                            raise ValueError("Invalid bridge FASTA header")
                        if used_fai:
                            cur_seq_len += len(line.strip())
                    handles[cur_bin].write(line)
                    needs_nl[cur_bin] = not line.endswith(b"\n")
            if used_fai and not retry_without_fai:
                if rec_idx + 1 != n_records or (rec_idx >= 0 and cur_seq_len != lengths[rec_idx]):
                    retry_without_fai = True
        finally:
            for fh in handles:
                fh.close()
        if not retry_without_fai:
            kept = True
            return dict(
                chunk_paths=chunk_paths,
                name_to_ordinal=name_to_ordinal,
                scratch_token=res_token,
            )
    finally:
        if not kept:
            for p in chunk_paths:
                try:
                    p.unlink()
                except OSError:
                    pass
            sb.release(res_token)
    if retry_without_fai:
        return _plan_whole_record_chunks_from_fasta(
            fasta_path,
            max_chunks=max_chunks,
            min_bases=min_bases,
            tmp_dir=tmp_dir,
            prefix=prefix,
            max_file_bytes=max_file_bytes,
            min_mean_bp=min_mean_bp,
            n_outputs=n_outputs,
            has_cigar=has_cigar,
            scratch_budget=scratch_budget,
            _allow_fai=False,
        )
    return None


def _plan_whole_record_chunks_from_records(
    records_dict,
    *,
    max_chunks,
    min_bases,
    tmp_dir,
    prefix,
    n_outputs=2,
    has_cigar=True,
    scratch_budget=None,
    already_reserved_bytes=0,
):
    """Split an in-memory ordered dict {name: (seq, orig_offset)} into K whole-record chunk FASTAs."""
    if max_chunks < 2 or len(records_dict) < 2:
        return None
    names = list(records_dict.keys())
    lengths = [len(records_dict[n][0]) for n in names]
    total_bases = sum(lengths)
    if total_bases < min_bases:
        return None
    est_bytes = total_bases + sum(len(n) + 3 for n in names)
    sb = _SCRATCH_BUDGET if scratch_budget is None else scratch_budget
    staging_bytes = _estimate_chunk_staging_scratch_bytes(
        est_bytes, n_outputs=n_outputs, n_chunks=min(max_chunks, len(names)), has_cigar=has_cigar,
    )
    extra_needed = max(0, staging_bytes - max(0, int(already_reserved_bytes)))
    res_token = sb.try_reserve(tmp_dir, extra_needed, margin=SCRATCH_SAFETY_MARGIN_BYTES)
    if res_token is None:
        return None

    kept = False
    try:
        k = min(int(max_chunks), len(names))
        assignment = _assign_lpt_bins(lengths, k)
        chunk_paths = [Path(tmp_dir) / f"{prefix}_c{i}.fa" for i in range(k)]
        handles = [p.open("w") for p in chunk_paths]
        try:
            for orig_idx, name in enumerate(names):
                seq, _offset = records_dict[name]
                handles[assignment[orig_idx]].write(f">{name}\n{seq}\n")
        finally:
            for fh in handles:
                fh.close()
        kept = True
        return dict(
            chunk_paths=chunk_paths,
            name_to_ordinal={name: i for i, name in enumerate(names)},
            validated_unique=True,
            scratch_token=res_token,
        )
    finally:
        if not kept:
            sb.release(res_token)


def _merge_chunk_pafs(chunk_pafs, out_paf, name_to_ordinal):
    """K-way streaming merge of chunk PAFs into exact original query ordinal and intra-query order."""
    handles = []
    try:
        heap = []
        prev_ord = [-1] * len(chunk_pafs)
        line_seq = [0] * len(chunk_pafs)
        for ci, paf in enumerate(chunk_pafs):
            fh = Path(paf).open("rb")
            handles.append(fh)
            line = fh.readline()
            if line:
                qname = line.split(b"\t", 1)[0].decode()
                if qname not in name_to_ordinal:
                    raise RuntimeError("Unknown query name in chunk PAF: " + qname)
                ordinal = name_to_ordinal[qname]
                prev_ord[ci] = ordinal
                heapq.heappush(heap, (ordinal, 0, ci, line))
        with Path(out_paf).open("wb") as out:
            while heap:
                ordinal, _seq_no, ci, line = heapq.heappop(heap)
                out.write(line)
                nxt = handles[ci].readline()
                if nxt:
                    qname = nxt.split(b"\t", 1)[0].decode()
                    if qname not in name_to_ordinal:
                        raise RuntimeError("Unknown query name in chunk PAF: " + qname)
                    nxt_ord = name_to_ordinal[qname]
                    if nxt_ord < prev_ord[ci]:
                        raise RuntimeError(
                            "Non-monotonic chunk PAF query order; single-part target invariant violated"
                        )
                    prev_ord[ci] = nxt_ord
                    line_seq[ci] += 1
                    heapq.heappush(heap, (nxt_ord, line_seq[ci], ci, nxt))
    finally:
        for fh in handles:
            fh.close()


def _low_copy_anchors(a, b, k):
    """Bound the repeat search to four copies per word on *both* flanks."""
    counts = Counter(a[i:i+k] for i in range(len(a) - k + 1))
    positions = defaultdict(list)
    for j in range(len(b) - k + 1):
        word = b[j:j+k]
        if 0 < counts[word] <= 4 and len(positions[word]) <= 4:
            positions[word].append(j)
    # Descending target coordinates within a query position prevent the
    # strictly increasing subsequence from using that position twice.
    band = min(len(a), len(b)) // 20
    for i in range(len(a) - k + 1):
        hits = positions.get(a[i:i+k], ())
        if len(hits) <= 4:
            for j in reversed(hits):
                if abs(i - j) <= band:
                    yield i, j


def _low_copy_identity(a, b, chain, k):
    """Score a concrete end-to-end alignment, charging all unmatched bases.

    Nonoverlapping exact words pin the diagonal after indels. In between,
    score ungapped columns then charge the entire length difference as edits.
    This conservative lower bound cannot hide a deletion in overlapping words.
    """
    x = y = matches = columns = 0
    for i, j in chain + [(len(a), len(b))]:
        if i < x or j < y:
            continue
        matches += sum(u == v for u, v in zip(a[x:i], b[y:j]))
        columns += max(i - x, j - y)
        if i < len(a):
            matches += k
            columns += k
            x, y = i + k, j + k
    return matches / columns


def _chain_anchors(anchors):
    from bisect import bisect_left

    tails = []
    tail_idx = []
    prev = [-1] * len(anchors)
    for idx, (_, j) in enumerate(anchors):
        p = bisect_left(tails, j)
        if p == len(tails):
            tails.append(j)
            tail_idx.append(idx)
        else:
            tails[p] = j
            tail_idx[p] = idx
        if p > 0:
            prev[idx] = tail_idx[p - 1]
    chain = []
    cur = tail_idx[-1]
    while cur >= 0:
        chain.append(anchors[cur])
        cur = prev[cur]
    chain.reverse()
    return chain


def homologous_overlap(left_seq, right_seq, *, k=21, min_identity=0.94, min_span_frac=0.90):
    """Prove a forward overlap by unique words or a stricter long low-copy chain."""
    s1, s2 = left_seq.upper(), right_seq.upper()
    la, lb = len(s1), len(s2)
    min_len = min(la, lb)
    if min_len < 500 or not (95 * lb <= 100 * la <= 105 * lb):
        return False
    if "N" in s1 or "N" in s2:
        return False
    max_end_clip = (min(500, min_len // 20) if min_len >= 2000
                    else min(80, max(25, min_len // 10)))

    def _ends_ok(chain):
        return not (
            (chain[0][0] > max_end_clip and chain[0][1] > max_end_clip)
            or ((la - (chain[-1][0] + k)) > max_end_clip
                and (lb - (chain[-1][1] + k)) > max_end_clip)
        )

    pos1 = {}
    for i in range(la - k + 1):
        km = s1[i : i + k]
        pos1[km] = -1 if km in pos1 else i
    pos2 = {}
    for j in range(lb - k + 1):
        km = s2[j : j + k]
        pos2[km] = -1 if km in pos2 else j
    anchors = sorted(
        (i, pos2[km])
        for km, i in pos1.items()
        if i >= 0 and pos2.get(km, -1) >= 0
    )
    if len(anchors) >= 8:
        chain = _chain_anchors(anchors)
        if len(chain) >= 8 and _ends_ok(chain):
            matches = 0
            total = 0
            lead = min(chain[0][0], chain[0][1])
            if lead > 0:
                a_seg = s1[chain[0][0] - lead : chain[0][0]]
                b_seg = s2[chain[0][1] - lead : chain[0][1]]
                matches += sum(x == y for x, y in zip(a_seg, b_seg))
                total += lead
            for idx, (i, j) in enumerate(chain):
                matches += k
                total += k
                if idx + 1 < len(chain):
                    ni, nj = chain[idx + 1]
                    di, dj = ni - (i + k), nj - (j + k)
                    if di < 0 or dj < 0:
                        ov = max(-di, -dj)
                        matches -= min(k, ov)
                        total += abs(di - dj) - min(k, ov)
                    elif di > 0 or dj > 0:
                        span = max(di, dj)
                        common = min(di, dj)
                        if common > 0:
                            matches += sum(
                                x == y
                                for x, y in zip(s1[i + k : i + k + common], s2[j + k : j + k + common])
                            )
                        total += span
            tail = min(la - (chain[-1][0] + k), lb - (chain[-1][1] + k))
            if tail > 0:
                a_seg = s1[chain[-1][0] + k : chain[-1][0] + k + tail]
                b_seg = s2[chain[-1][1] + k : chain[-1][1] + k + tail]
                matches += sum(x == y for x, y in zip(a_seg, b_seg))
                total += tail
            if total >= min_len * min_span_frac and (matches / max(1, total)) >= min_identity:
                return True
    if min_len < 2000 or (s1 + s2).strip("ACGT"):
        return False
    anchors = list(_low_copy_anchors(s1, s2, k))
    if len(anchors) < 8:
        return False
    chain = _chain_anchors(anchors)
    if len(chain) < 8 or not _ends_ok(chain):
        return False
    span = min(chain[-1][axis] - chain[0][axis] + k for axis in (0, 1))
    return (span >= min_len * max(.90, min_span_frac)
            and _low_copy_identity(s1, s2, chain, k) >= max(.96, min_identity))


def verified_original_overlap(left_seq, right_seq, trim, left_overlap=None):
    """Prove an exact shared end or homologous independently projected slices."""
    l_ov = trim if left_overlap is None else left_overlap
    if (type(trim) is not int or type(l_ov) is not int
            or trim <= 0 or trim > len(right_seq)
            or l_ov <= 0 or l_ov > len(left_seq)):
        return False
    if l_ov == trim:
        a = left_seq[-trim:].upper()
        b = right_seq[:trim].upper()
        if a == b and "N" not in a:
            return True
    return 500 <= min(l_ov, trim) and homologous_overlap(left_seq[-l_ov:], right_seq[:trim])


def _fetch_fasta_intervals_via_fai(path, by_chrom):
    """O(1)-seek interval extraction via a fresh validated .fai index.

    Returns dict[(chrom, start0, end0) -> seq_upper] or None to fall back to streaming.
    """
    src = Path(path)
    fai = Path(str(src) + ".fai")
    try:
        if not fai.is_file():
            return None
        src_st = src.stat()
        fai_st = fai.stat()
        if fai_st.st_size == 0 or fai_st.st_mtime_ns < src_st.st_mtime_ns:
            return None
        wanted_bytes = {c.encode("utf-8") for c in by_chrom}
        rows = {}
        row_count = 0
        max_expected_end = 0
        max_nl_pad = 0
        with fai.open("rb") as f_fai:
            for raw_line in f_fai:
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split(b"\t")
                if len(parts) < 5 or not parts[0]:
                    return None
                seq_len = int(parts[1])
                seq_off = int(parts[2])
                line_bases = int(parts[3])
                line_bytes = int(parts[4])
                if (
                    seq_len < 0
                    or seq_off <= 0
                    or line_bases <= 0
                    or line_bytes < line_bases
                    or seq_off > src_st.st_size
                ):
                    return None
                full_lines, rem = divmod(seq_len, line_bases)
                nl_pad = line_bytes - line_bases
                row_end = seq_off + full_lines * line_bytes + (rem + nl_pad if rem else 0)
                if row_end > src_st.st_size + nl_pad + 4:
                    return None
                if row_end >= max_expected_end:
                    max_expected_end = row_end
                    max_nl_pad = nl_pad
                row_count += 1
                raw_name = parts[0]
                if raw_name in wanted_bytes:
                    name_str = raw_name.decode("utf-8")
                    if name_str not in rows:
                        rows[name_str] = (seq_len, seq_off, line_bases, line_bytes)
        if row_count == 0 or abs(src_st.st_size - max_expected_end) > max_nl_pad + 4:
            return None

        results = {}
        with src.open("rb") as f_src:
            for chrom, spans in by_chrom.items():
                meta = rows.get(chrom)
                if meta is None:
                    continue
                seq_len, seq_off, line_bases, line_bytes = meta
                hdr_off = _find_header_offset_before(f_src, seq_off)
                if hdr_off is None:
                    return None
                f_src.seek(hdr_off)
                header = f_src.readline()
                if not header.startswith(b">"):
                    return None
                hdr_parts = header[1:].split()
                if not hdr_parts or hdr_parts[0].decode("utf-8") != chrom or f_src.tell() != seq_off:
                    return None
                for start0, end0 in spans:
                    if end0 > seq_len:
                        continue
                    if start0 == end0:
                        results[(chrom, start0, end0)] = ""
                        continue
                    b_start = seq_off + (start0 // line_bases) * line_bytes + (start0 % line_bases)
                    last = end0 - 1
                    b_last = seq_off + (last // line_bases) * line_bytes + (last % line_bases)
                    n_bytes = b_last - b_start + 1
                    if b_start < seq_off or b_last >= src_st.st_size or n_bytes < (end0 - start0):
                        return None
                    f_src.seek(b_start)
                    raw = f_src.read(n_bytes)
                    if len(raw) != n_bytes or b">" in raw:
                        return None
                    cleaned = raw.translate(None, _FASTA_WS_TABLE)
                    if len(cleaned) != end0 - start0:
                        return None
                    results[(chrom, start0, end0)] = cleaned.decode("utf-8").upper()
        return results
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def fetch_fasta_intervals(fasta_path, intervals, *, chunk_size=65536):
    """Fetch exact uppercase [start0, end0) slices from a FASTA in <1 MB RAM.

    Uses O(1) byte-offset seeking when a fresh validated `<fasta>.fai` exists;
    otherwise performs a single bounded streaming pass that skips non-target
    chromosomes without buffering, accumulates only bytes overlapping requested
    intervals, and exits immediately once all requested intervals are satisfied.
    """
    by_chrom = {}
    for chrom, start0, end0 in intervals:
        s0, e0 = int(start0), int(end0)
        if not chrom or s0 < 0 or e0 < s0:
            continue
        by_chrom.setdefault(chrom, set()).add((s0, e0))
    if not by_chrom:
        return {}
    by_chrom_sorted = {c: sorted(spans) for c, spans in by_chrom.items()}

    via_fai = _fetch_fasta_intervals_via_fai(fasta_path, by_chrom_sorted)
    if via_fai is not None:
        return via_fai

    results = {}
    remaining = set(by_chrom_sorted)
    current_chrom = None
    active = False
    chrom_offset = 0
    chrom_intervals = ()
    max_end = 0
    next_idx = 0
    open_intervals = []
    buffers = {}

    def _finalize_current():
        nonlocal active, open_intervals, buffers
        if not active or current_chrom is None:
            return
        for s0, e0 in chrom_intervals:
            if e0 <= chrom_offset:
                chunks = buffers.get((s0, e0))
                if chunks is not None:
                    seq = b"".join(chunks).decode("utf-8").upper()
                    if len(seq) == e0 - s0:
                        results[(current_chrom, s0, e0)] = seq
        remaining.discard(current_chrom)
        active = False
        open_intervals = []
        buffers = {}

    def _start_chrom(name):
        nonlocal current_chrom, active, chrom_offset, chrom_intervals, max_end, next_idx, open_intervals, buffers
        current_chrom = name
        chrom_offset = 0
        if name in remaining:
            active = True
            chrom_intervals = by_chrom_sorted[name]
            max_end = max(e0 for _, e0 in chrom_intervals)
            next_idx = 0
            open_intervals = []
            buffers = {(s0, e0): [] for s0, e0 in chrom_intervals}
            if max_end == 0:
                _finalize_current()
        else:
            active = False
            chrom_intervals = ()
            max_end = 0
            next_idx = 0
            open_intervals = []
            buffers = {}

    with open(fasta_path, "rb") as stream:
        at_line_start = True
        in_header = False
        header_buf = bytearray()
        while True:
            chunk = stream.readline(chunk_size)
            if not chunk:
                if in_header:
                    hdr_parts = bytes(header_buf[1:]).split()
                    if hdr_parts:
                        _start_chrom(hdr_parts[0].decode("utf-8"))
                _finalize_current()
                break
            ends_nl = chunk.endswith(b"\n")
            if in_header:
                if len(header_buf) < 4096:
                    header_buf.extend(chunk[: 4096 - len(header_buf)])
                if ends_nl:
                    in_header = False
                    hdr_parts = bytes(header_buf[1:]).split()
                    header_buf.clear()
                    if hdr_parts:
                        _start_chrom(hdr_parts[0].decode("utf-8"))
                        if not remaining:
                            break
                at_line_start = ends_nl
                continue
            if at_line_start and chunk.startswith(b">"):
                _finalize_current()
                if not remaining:
                    break
                if ends_nl:
                    hdr_parts = chunk[1:].split()
                    if hdr_parts:
                        _start_chrom(hdr_parts[0].decode("utf-8"))
                        if not remaining:
                            break
                else:
                    in_header = True
                    header_buf.clear()
                    header_buf.extend(chunk[:4096])
                at_line_start = ends_nl
                continue
            at_line_start = ends_nl
            if not active:
                continue
            seq_chunk = chunk.translate(None, _FASTA_WS_TABLE)
            clen = len(seq_chunk)
            if not clen:
                continue
            c_start = chrom_offset
            c_end = chrom_offset + clen
            while next_idx < len(chrom_intervals) and chrom_intervals[next_idx][0] < c_end:
                open_intervals.append(chrom_intervals[next_idx])
                next_idx += 1
            if open_intervals:
                still_open = []
                for s0, e0 in open_intervals:
                    ov_s = s0 if s0 > c_start else c_start
                    ov_e = e0 if e0 < c_end else c_end
                    if ov_s < ov_e:
                        buffers[(s0, e0)].append(seq_chunk[ov_s - c_start : ov_e - c_start])
                    if e0 > c_end:
                        still_open.append((s0, e0))
                open_intervals = still_open
            chrom_offset = c_end
            if chrom_offset >= max_end:
                _finalize_current()
                if not remaining:
                    break

    return results


def extract_baseline_internal_islands(baseline_path, chromosome, gap_span0):
    """Extract ordered non-N internal island sequences inside a merged gap span."""
    if not baseline_path or not chromosome or not gap_span0 or len(gap_span0) != 2:
        return []
    start0, end0 = int(gap_span0[0]), int(gap_span0[1])
    if not (0 <= start0 < end0):
        return []
    fetched = fetch_fasta_intervals(baseline_path, [(chromosome, start0, end0)])
    region = fetched.get((chromosome, start0, end0))
    if not region:
        return []
    return [m.group(0) for m in re.finditer(r"[^N]+", region)]


def islands_uniquely_retained_in_order(seq, islands):
    """Return True iff every internal island appears once and in order inside seq."""
    if not islands:
        return True
    haystack = (seq or "").upper()
    prev_end = 0
    for island in islands:
        pat = (island or "").upper()
        if not pat:
            return False
        first = haystack.find(pat)
        if first < 0 or haystack.find(pat, first + 1) >= 0 or first < prev_end:
            return False
        prev_end = first + len(pat)
    return True


def bridge_certifies_short_island(candidate_seq, evidence, islands):
    """Check CGAT short_island() prerequisites for replacing a single <2500 bp island."""
    if len(islands) != 1:
        return False
    island = (islands[0] or "").upper()
    if not (1 <= len(island) < 2500) or not re.fullmatch(r"[ACGT]+", island):
        return False
    seq = (candidate_seq or "").upper()
    if not seq or not re.fullmatch(r"[ACGT]+", seq):
        return False
    if island in seq or rc(island) in seq:
        return False
    if not isinstance(evidence, dict):
        return False
    a = evidence.get("assessment") or {}
    if (
        a.get("policy") != "read-slippage-v1"
        or a.get("decision") != "pass"
        or a.get("severe_dispersion") is not False
        or evidence.get("confidence_tier") != "multi_molecule"
        or evidence.get("bridge_method") != "spanning_read_consensus"
        or evidence.get("polish_method") not in CONSENSUS_METHODS
        or a.get("winner_votes", 0) < 3
        or a["winner_votes"]
        <= max((len(alt.get("lengths") or ()) for alt in (evidence.get("alternative_clusters") or ())), default=0)
    ):
        return False
    proof = a.get("locus_proof") or {}
    molecules = proof.get("molecules") if isinstance(proof, dict) else None
    return isinstance(molecules, list) and len(molecules) >= 3


def bridge_preserves_or_proves_islands(bridge, islands):
    """Return True iff a merged-gap bridge retains all islands or meets short_island certification."""
    if not islands:
        return True
    candidate, evidence = bridge
    if candidate.get("length", 0) <= 0:
        return False
    seq = candidate.get("seq", "")
    if islands_uniquely_retained_in_order(seq, islands):
        return True
    return bridge_certifies_short_island(seq, evidence, islands)


def _project_donor_to_right_wing(donor_pos, r_anchor, qlen):
    """Project oriented donor cut position onto wing_R using exact --eqx CIGAR."""
    qs, qe = r_anchor["query"]
    ts, te = r_anchor["target"]
    q = qs if r_anchor["strand"] == "+" else qlen - qe
    t = ts
    if donor_pos < q:
        if donor_pos >= q - ts:
            return ts - (q - donor_pos)
        return None
    for n, op in re.findall(r"(\d+)([=XID])", r_anchor["cigar"]):
        n = int(n)
        if op in ("=", "X"):
            if q <= donor_pos <= q + n:
                return t + (donor_pos - q)
            q += n
            t += n
        elif op == "I":
            if q <= donor_pos <= q + n:
                return t
            q += n
        else:
            t += n
    return te if donor_pos == q else None


def _project_donor_to_left_wing(donor_pos, l_anchor, qlen):
    """Project oriented donor cut position onto wing_L using exact --eqx CIGAR."""
    qs, qe = l_anchor["query"]
    ts, te = l_anchor["target"]
    q = qs if l_anchor["strand"] == "+" else qlen - qe
    t = ts
    if donor_pos < q:
        return None
    for n, op in re.findall(r"(\d+)([=XID])", l_anchor["cigar"]):
        n = int(n)
        if op in ("=", "X"):
            if q <= donor_pos <= q + n:
                return t + (donor_pos - q)
            q += n
            t += n
        elif op == "I":
            if q <= donor_pos <= q + n:
                return t
            q += n
        else:
            t += n
    if q <= donor_pos <= q + l_anchor["clip"]:
        return te + (donor_pos - q)
    return None


def _prune_dominated_anchors(anchors, side, wing_len):
    """Drop gap-edge repeat monomer echoes strictly dominated by a deep unique-interior anchor."""
    if len(anchors) <= 1:
        return anchors

    def reach(a):
        return (wing_len - a["target"][0]) if side == "L" else a["target"][1]

    out = []
    for a in anchors:
        ra, bpa = reach(a), a["bp"]
        if any(
            b is not a
            and b["strand"] == a["strand"]
            and reach(b) >= ra + 3000
            and b["bp"] >= bpa * 1.5
            for b in anchors
        ):
            continue
        out.append(a)
    return out


def _short_clip_similarity(a, b):
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _top_kmer_fraction(seq, k=5, top=10):
    if len(seq) < k:
        return 0.0
    counts = Counter(seq[i : i + k] for i in range(len(seq) - k + 1))
    total = sum(counts.values())
    if not total:
        return 0.0
    return sum(n for _, n in counts.most_common(top)) / total


def _has_unique_region(seq, window=1000):
    if len(seq) < window:
        return _top_kmer_fraction(seq) < REPEAT_TOP_KMER_FRAC
    return any(
        _top_kmer_fraction(seq[i : i + window]) < REPEAT_TOP_KMER_FRAC
        for i in range(0, len(seq) - window + 1, window)
    )


@lru_cache(maxsize=256)
def _wing_kmer_profile(wing, block=1000, k=5, top=10):
    """Precompute memoized uniqueness flag and exact block-sum upper bounds for a wing.

    Because the sum of any `top` k-mer counts across disjoint blocks is bounded
    above by the sum of each block's own top-`top` counts (plus `k - 1` boundary
    k-mers per block edge), any slice whose upper bound is < REPEAT_TOP_KMER_FRAC
    is mathematically guaranteed to have exact _top_kmer_fraction < REPEAT_TOP_KMER_FRAC
    without rescanning tens of thousands of 5-mers per alignment.
    """
    has_unique = _has_unique_region(wing, window=block)
    if not has_unique:
        return False, ()
    prefix = [0]
    n = len(wing)
    for start in range(0, n - block + 1, block):
        blk = wing[start : start + block]
        counts = Counter(blk[i : i + k] for i in range(block - k + 1))
        top_sum = sum(c for _, c in counts.most_common(top))
        prefix.append(prefix[-1] + top_sum + (k - 1))
    return True, tuple(prefix)


def _wing_slice_is_repetitive(wing, ts, te, *, block=1000, k=5, top=10):
    """Exact equivalent of _top_kmer_fraction(wing[ts:te]) >= REPEAT_TOP_KMER_FRAC and _has_unique_region(wing)."""
    has_unique, prefix = _wing_kmer_profile(wing, block=block, k=k, top=top)
    if not has_unique:
        return False
    span = te - ts
    total = span - k + 1
    if total <= 0:
        return False
    b0 = (ts + block - 1) // block
    b1 = te // block
    if b1 > b0 and b1 < len(prefix):
        cap_left = b0 * block - ts
        cap_right = te - b1 * block
        upper = cap_left + (prefix[b1] - prefix[b0]) + cap_right + (k - 1)
        if upper / total < REPEAT_TOP_KMER_FRAC:
            return False
    return _top_kmer_fraction(wing[ts:te], k=k, top=top) >= REPEAT_TOP_KMER_FRAC


@lru_cache(maxsize=256)
def _cached_terminal(wing, face_side):
    from TandemTail import terminal
    return terminal(wing, face_side)


def _kmer_cosine(a, b, k=7):
    if len(a) < k or len(b) < k:
        return 0.0
    ca = Counter(a[i : i + k] for i in range(len(a) - k + 1))
    cb = Counter(b[i : i + k] for i in range(len(b) - k + 1))
    dot = sum(v * cb.get(m, 0) for m, v in ca.items())
    na = sum(v * v for v in ca.values()) ** 0.5
    nb = sum(v * v for v in cb.values()) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def fasta(path):
    name, pieces = None, []
    with open(path) as stream:
        for line in stream:
            if line.startswith(">"):
                if name is not None:
                    yield name, "".join(pieces).upper()
                name, pieces = line[1:].split()[0], []
            elif line.strip():
                if name is None:
                    raise ValueError("Invalid bridge FASTA")
                pieces.append(line.strip())
    if name is not None:
        yield name, "".join(pieces).upper()


def located_fasta(path):
    with open(path, "rb") as stream:
        line = stream.readline()
        while line:
            offset = stream.tell() - len(line)
            if not line.startswith(b">"):
                raise ValueError("Invalid bridge FASTA header")
            name = line[1:].split()[0].decode()
            pieces = []
            line = stream.readline()
            while line and not line.startswith(b">"):
                pieces.append(line.strip())
                line = stream.readline()
            yield name, b"".join(pieces).decode().upper(), offset


def _find_header_offset_before(stream, seq_offset):
    """Find the exact byte offset of the '>' header line immediately preceding seq_offset."""
    if seq_offset <= 0:
        return None
    back = min(seq_offset, 4096)
    while True:
        start = seq_offset - back
        stream.seek(start)
        buf = stream.read(back)
        if not buf or buf[-1:] != b"\n":
            return None
        prev_nl = buf.rfind(b"\n", 0, len(buf) - 1)
        if prev_nl != -1:
            return start + prev_nl + 1
        if start == 0:
            return 0
        if back >= seq_offset:
            return None
        back = min(seq_offset, back * 2)


def _extract_fasta_records_via_fai(path, wanted_ids, check_duplicate_ids):
    """O(1)-seek extraction via a fresh validated .fai index, preserving exact file order.

    Returns dict[name -> (seq_upper, header_offset)] or None to fall back to streaming scan.
    Raises ValueError on duplicate IDs in check_duplicate_ids.
    """
    src = Path(path)
    fai = Path(str(src) + ".fai")
    try:
        if not fai.is_file():
            return None
        src_st = src.stat()
        fai_st = fai.stat()
        if fai_st.st_size == 0 or fai_st.st_mtime_ns < src_st.st_mtime_ns:
            return None
        wanted_bytes = {w.encode("utf-8") for w in wanted_ids}
        dup_bytes = {w.encode("utf-8") for w in check_duplicate_ids}
        matches = []
        seen_wanted = set()
        row_count = 0
        max_expected_end = 0
        max_nl_pad = 0
        with fai.open("rb") as f_fai:
            for raw_line in f_fai:
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split(b"\t")
                if len(parts) < 5 or not parts[0]:
                    return None
                seq_len = int(parts[1])
                seq_off = int(parts[2])
                line_bases = int(parts[3])
                line_bytes = int(parts[4])
                if (
                    seq_len < 0
                    or seq_off <= 0
                    or line_bases <= 0
                    or line_bytes < line_bases
                    or seq_off > src_st.st_size
                ):
                    return None
                full_lines, rem = divmod(seq_len, line_bases)
                nl_pad = line_bytes - line_bases
                row_end = seq_off + full_lines * line_bytes + (rem + nl_pad if rem else 0)
                if row_end > src_st.st_size + nl_pad + 4:
                    return None
                if row_end >= max_expected_end:
                    max_expected_end = row_end
                    max_nl_pad = nl_pad
                row_count += 1
                raw_name = parts[0]
                if raw_name in wanted_bytes:
                    name_str = raw_name.decode("utf-8")
                    if raw_name in seen_wanted:
                        if raw_name in dup_bytes:
                            raise ValueError("Duplicate bridge molecule ID: " + name_str)
                        continue
                    seen_wanted.add(raw_name)
                    matches.append((name_str, seq_len, seq_off, line_bases, line_bytes))
        if row_count == 0 or len(seen_wanted) != len(wanted_bytes):
            return None
        # Verify the .fai reaches the end of the FASTA (and no unsorted row exceeds EOF)
        # so a truncated or malformed .fai cannot hide trailing duplicates.
        if abs(src_st.st_size - max_expected_end) > max_nl_pad + 4:
            return None

        results = {}
        with src.open("rb") as f_src:
            for name_str, seq_len, seq_off, _lb, _lby in matches:
                hdr_off = _find_header_offset_before(f_src, seq_off)
                if hdr_off is None:
                    return None
                f_src.seek(hdr_off)
                header = f_src.readline()
                if not header.startswith(b">"):
                    return None
                hdr_parts = header[1:].split()
                if not hdr_parts or hdr_parts[0].decode("utf-8") != name_str:
                    return None
                if f_src.tell() != seq_off:
                    return None
                seq = b"".join(l.strip() for l in _record_lines(f_src)).decode("utf-8").upper()
                if len(seq) != seq_len:
                    return None
                results[name_str] = (seq, hdr_off)
        return results
    except ValueError as exc:
        if str(exc).startswith("Duplicate bridge molecule ID:"):
            raise
        return None
    except (OSError, UnicodeDecodeError):
        return None


_FASTA_WS_TABLE = b" \t\r\n"


def _scan_fasta_wanted_binary(path, wanted_ids, check_duplicate_ids):
    """Chunked binary FASTA scanner that skips decoding 99.9% non-matching records.

    Uses C-speed bytes.find(b'\\n>') over 8 MiB chunks, exits early when duplicate checking
    is unnecessary, and evicts OS page cache windows on multi-GB files.
    """
    wanted_bytes = {w.encode("utf-8") for w in wanted_ids}
    dup_set = set(check_duplicate_ids)
    need_full_scan = bool(dup_set)
    results = {}

    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    sequential = getattr(os, "POSIX_FADV_SEQUENTIAL", None)

    def _finalize(rec_name, rec_off, rec_chunks):
        if rec_name in results:
            if rec_name in dup_set:
                raise ValueError("Duplicate bridge molecule ID: " + rec_name)
            return
        seq = b"".join(rec_chunks).translate(None, _FASTA_WS_TABLE).decode("utf-8").upper()
        results[rec_name] = (seq, rec_off)

    with open(path, "rb") as stream:
        fd = stream.fileno()
        try:
            file_size = os.fstat(fd).st_size
        except OSError:
            file_size = 0
        use_fadvise = fadvise is not None and dontneed is not None and file_size >= 32 * 1024 * 1024
        if use_fadvise and sequential is not None:
            try:
                fadvise(fd, 0, 0, sequential)
            except OSError:
                pass
        evicted_to = 0

        buf = b""
        buf_file_off = 0
        pos = 0
        first_record = True
        in_wanted = False
        cur_name = None
        cur_off = 0
        cur_chunks = []

        while True:
            chunk = stream.read(_FASTA_SCAN_CHUNK_BYTES)
            eof = not chunk
            if pos:
                buf = buf[pos:] + chunk if chunk else buf[pos:]
                buf_file_off += pos
                pos = 0
            elif chunk:
                buf = buf + chunk

            if use_fadvise and buf_file_off - evicted_to >= 64 * 1024 * 1024:
                try:
                    fadvise(fd, evicted_to, buf_file_off - evicted_to, dontneed)
                except OSError:
                    pass
                evicted_to = buf_file_off

            if not buf:
                if eof:
                    if in_wanted:
                        _finalize(cur_name, cur_off, cur_chunks)
                    break
                continue

            if first_record:
                if not buf.startswith(b">"):
                    raise ValueError("Invalid bridge FASTA header")
                nl = buf.find(b"\n", 0)
                if nl == -1 and not eof:
                    continue
                hdr = buf[1 : nl if nl != -1 else len(buf)]
                parts = hdr.split()
                raw_id = parts[0] if parts else b""
                first_record = False
                cur_off = buf_file_off
                if raw_id in wanted_bytes:
                    in_wanted = True
                    cur_name = raw_id.decode("utf-8")
                    cur_chunks = []
                else:
                    in_wanted = False
                pos = (nl + 1) if nl != -1 else len(buf)

            while True:
                if pos < len(buf) and buf[pos : pos + 1] == b">":
                    next_hdr = pos
                else:
                    idx = buf.find(b"\n>", pos)
                    if idx != -1:
                        next_hdr = idx + 1
                    else:
                        if eof:
                            if in_wanted:
                                cur_chunks.append(buf[pos:])
                                _finalize(cur_name, cur_off, cur_chunks)
                                in_wanted = False
                                cur_chunks = []
                            pos = len(buf)
                            break
                        safe_end = len(buf) - 1
                        if safe_end > pos:
                            if in_wanted:
                                cur_chunks.append(buf[pos:safe_end])
                            pos = safe_end
                        break

                if in_wanted:
                    cur_chunks.append(buf[pos:next_hdr])
                    _finalize(cur_name, cur_off, cur_chunks)
                    in_wanted = False
                    cur_chunks = []
                    if not need_full_scan and len(results) == len(wanted_bytes):
                        return results

                nl = buf.find(b"\n", next_hdr)
                if nl == -1 and not eof:
                    pos = next_hdr
                    break
                hdr = buf[next_hdr + 1 : nl if nl != -1 else len(buf)]
                parts = hdr.split()
                raw_id = parts[0] if parts else b""
                cur_off = buf_file_off + next_hdr
                if raw_id in wanted_bytes:
                    in_wanted = True
                    cur_name = raw_id.decode("utf-8")
                    cur_chunks = []
                else:
                    in_wanted = False
                pos = (nl + 1) if nl != -1 else len(buf)

            if eof:
                break

        if use_fadvise and file_size > evicted_to:
            try:
                fadvise(fd, evicted_to, file_size - evicted_to, dontneed)
            except OSError:
                pass
    return results


def _extract_fasta_records(path, wanted_ids, *, check_duplicate_ids=frozenset()):
    """Extract wanted FASTA records with exact header byte offsets in file order.

    Prefers O(1) .fai random seeks when a fresh validated index exists; otherwise uses
    the fast chunked binary '\\n>' scanner.
    """
    if not wanted_ids:
        return {}
    via_fai = _extract_fasta_records_via_fai(path, wanted_ids, check_duplicate_ids)
    if via_fai is not None:
        return via_fai
    return _scan_fasta_wanted_binary(path, wanted_ids, check_duplicate_ids)


def _prune_top_k_dict(bucket, cap):
    """Prune dict[key -> score_tuple] in-place to exact deterministic Top-cap (highest score, smallest key)."""
    if cap <= 0:
        bucket.clear()
        return
    if len(bucket) <= cap:
        return
    top = heapq.nsmallest(
        cap,
        bucket.items(),
        key=lambda kv: (tuple(-v for v in kv[1]), kv[0]),
    )
    bucket.clear()
    bucket.update(top)


def _record_top_k(bucket, key, score, cap):
    """Record best score for key in bounded O(cap) memory while preserving exact global Top-cap."""
    if cap <= 0:
        return
    prev = bucket.get(key)
    if prev is None or score > prev:
        bucket[key] = score
        if len(bucket) >= max(16, cap * 4):
            _prune_top_k_dict(bucket, cap)


def rc(seq):
    return seq.translate(str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN"))[::-1]


def sha(seq):
    return hashlib.sha256(seq.encode()).hexdigest()


def _min_wing_anchor_bp(wing_len):
    """Minimum aligned anchor bp: 2000 bp on normal flanks; >=50% (>=500 bp) on 1-3.5 kb short islands."""
    if wing_len >= 3500:
        return 2000
    if wing_len >= 1000:
        return max(500, int(0.50 * wing_len))
    return 2000


def _terminal_matches(ops, window):
    used = matches = 0
    for n, op in ops:
        take = min(n, window - used)
        used += take
        matches += take * (op == "=")
        if used == window:
            break
    return matches


def project(fields, query, wing, side, edge, platform, *, edge_rescue=False):
    qlen, qs, qe = map(int, fields[1:4])
    strand = fields[4]
    tlen, ts, te, _, _, mq = map(int, fields[6:12])
    min_anchor_bp = 3000 if edge_rescue else _min_wing_anchor_bp(tlen)
    min_mapq = 0 if edge_rescue else 20
    if (
        qlen != len(query)
        or tlen != len(wing)
        or strand not in ("+", "-")
        or not min_mapq <= mq < 255
        or not 0 <= qs < qe <= qlen
        or not 0 <= ts < te <= tlen
        or min(qe - qs, te - ts) < min_anchor_bp
    ):
        return
    a, b = (qs, qe) if strand == "+" else (qlen - qe, qlen - qs)
    if side == "L":
        clip = tlen - te
        cut = b + clip
        if cut > qlen:
            return
    else:
        clip = ts
        cut = a - clip
        if cut < 0:
            return
    if edge_rescue and clip > min(edge, 200):
        return
    if clip > MAX_REPEAT_CLIP or (clip > edge and mq < 30):
        return
    cg = next((f[5:] for f in fields[12:] if f.startswith("cg:Z:")), "")
    ops = [(int(n), op) for n, op in _CIGAR_RE.findall(cg)]
    if not ops or "".join(f"{n}{op}" for n, op in ops) != cg:
        return
    if (
        sum(n for n, o in ops if o != "D") != qe - qs
        or sum(n for n, o in ops if o != "I") != te - ts
    ):
        raise ValueError("Bridge CIGAR disagrees with PAF")
    aligned = sum(n for n, o in ops if o in "=X")
    bases = sum(n for n, o in ops)
    if aligned < min_anchor_bp:
        return
    floor = 0.90 if platform == "ont" else 0.95
    strong_ont = platform == "ont" and aligned >= 5000 and mq >= 40 and clip <= edge
    global_floor = 0.87 if strong_ont and aligned >= 10000 else floor
    if edge_rescue:
        global_floor = {"hifi": 0.97, "ont": 0.93, "external": 0.98}[platform]
    ident = sum(n for n, o in ops if o == "=") / bases
    if ident < global_floor:
        return
    terminal = ops[::-1] if side == "L" else ops
    indel = terminal[0][1] not in "=X"
    matches = _terminal_matches(terminal, 200)
    calibrated = ident < floor or indel or matches < 200 * floor
    if indel and (not strong_ont or terminal[0][0] > 5):
        return
    if matches < 200 * floor and not (
        strong_ont and (matches >= 164 or _terminal_matches(terminal, 500) >= 435)
    ):
        return
    # Ordinary projection permits wholly repetitive wings for slippage assessment.
    # A cropped multi-copy rescue must never inherit that exception.
    if edge_rescue:
        if _top_kmer_fraction(wing[ts:te]) >= REPEAT_TOP_KMER_FRAC:
            return
    elif _wing_slice_is_repetitive(wing, ts, te):
        return

    def subseq(x, y):
        return query[x:y] if strand == "+" else rc(query[qlen - y : qlen - x])

    if side == "L":
        wing_tail = wing[te:]
        read_tail = subseq(b, cut)
    else:
        wing_tail = wing[:ts]
        read_tail = subseq(cut, a)

    clip_mode = "exact"
    if clip > 0:
        if clip <= edge:
            if read_tail != wing_tail:
                min_sim = max(0.80, floor - 0.05)
                sim = _short_clip_similarity(read_tail, wing_tail)
                if sim < min_sim:
                    # Allow two base errors even on a four-base tail, not an
                    # arbitrary unrelated 25 bp overhang.
                    tiny = clip <= 25 and sum(a != b for a, b in zip(read_tail, wing_tail)) <= 2
                    if not strong_ont or not (tiny or sim >= 0.72):
                        return
                    calibrated = True
                clip_mode = "tolerant_clip"
        elif clip <= MAX_REPEAT_CLIP and aligned >= 3000 and mq >= 30:
            boundary = (
                wing_tail[:REPEAT_BOUNDARY_BP]
                if side == "L"
                else wing_tail[-REPEAT_BOUNDARY_BP:]
            )
            if (
                _top_kmer_fraction(boundary) < REPEAT_TOP_KMER_FRAC
                or _top_kmer_fraction(wing_tail) < REPEAT_TOP_KMER_FRAC
                or _top_kmer_fraction(read_tail) < REPEAT_TOP_KMER_FRAC
                or _kmer_cosine(wing_tail, read_tail) < REPEAT_COSINE_FLOOR
            ):
                return
            clip_mode = "repeat_tail"
        else:
            return
    return dict(
        cut=cut,
        strand=strand,
        bp=aligned,
        mapq=mq,
        identity=ident,
        query=[qs, qe],
        target=[ts, te],
        clip=clip,
        clip_mode=clip_mode,
        cigar=cg,
        **({"ont_edge_calibrated": True} if calibrated else {}),
        **({"wing_len": tlen} if tlen <= 3500 else {}),
    )


def rank(c):
    l, r = c["anchors"]
    return (
        (l["identity"] + r["identity"]) / 2,
        l["bp"] + r["bp"],
        l["mapq"] + r["mapq"],
    )


def _dedup_side_anchors(anchors):
    best = {}
    for a in anchors:
        key = (a["strand"], a["cut"], a["target"][0], a["target"][1])
        score = (a["identity"], a["bp"], a["mapq"])
        if key not in best or score > (best[key]["identity"], best[key]["bp"], best[key]["mapq"]):
            best[key] = a
    return list(best.values())


def _core_anchor(f, seq, wing, side, edge, platform, strict):
    """Walk an eqx alignment on the oriented molecule. No linear repeat projection."""
    from TandemTail import terminal, homologous_tract, outer_probes

    qlen, qs, qe = map(int, f[1:4])
    strand = f[4]
    tlen, ts, te = map(int, f[6:9])
    mq = int(f[11])
    if not (
        qlen == len(seq)
        and tlen == len(wing)
        and 30 <= mq < 255
        and strand in ("+", "-")
        and 0 <= qs < qe <= qlen
        and 0 <= ts < te <= tlen
    ):
        return None
    left = side == "L"
    tract = _cached_terminal(wing, "R" if left else "L")
    length = tract["length"]
    if strict and strict["clip_mode"] != "repeat_tail":
        trim = 0
    elif tract["status"] == "tract" and length:
        trim = length
    else:
        return None
    # A strict opposite-side anchor can align into its own repeat. Its qualifying
    # placement is still measured on the inward non-tandem portion, not the repeat.
    face = min(te, tlen - length) if left else max(ts, length)
    lo, hi = (face - 3000, face) if left else (face, face + 3000)
    if lo < ts or hi > te or (trim and face != (tlen - trim if left else trim)):
        return None
    query = seq if strand == "+" else rc(seq)
    q, stop = (qs, qe) if strand == "+" else (qlen - qe, qlen - qs)
    t = ts
    path = []
    cigar = next((str(v)[5:] for v in f[12:] if str(v).startswith("cg:Z:")), "")
    for n, op in _CIGAR_RE.findall(cigar):
        n = int(n)
        dq = n if op != "D" else 0
        dt = n if op != "I" else 0
        if (
            not n
            or (op == "=" and query[q : q + n] != wing[t : t + n])
            or (op == "X" and any(a == b for a, b in zip(query[q : q + n], wing[t : t + n])))
        ):
            return None
        path.append((t, q, n, op))
        t += dt
        q += dq
    if not path or "".join(str(n) + op for _, _, n, op in path) != cigar or (t, q) != (te, stop):
        return None
    cuts = {}
    matches = columns = terminal_matches = terminal_columns = 0
    endlo, endhi = (hi - 200, hi) if left else (lo, lo + 200)
    for t, q, n, op in path:
        if op == "I":
            if t in (lo, hi):
                return None
            if lo < t < hi:
                columns += n
            if endlo <= t <= endhi:
                terminal_columns += n
            continue
        u, v = max(t, lo), min(t + n, hi)
        span = max(0, v - u)
        term = max(0, min(t + n, endhi) - max(t, endlo))
        columns += span
        terminal_columns += term
        if op == "=":
            matches += span
            terminal_matches += term
        if op in "=X":
            for boundary in (lo, hi):
                if (t <= boundary < t + n if boundary == lo else t < boundary <= t + n) and op == "=":
                    cuts[boundary] = q + boundary - t
    floor = 0.90 if platform == "ont" else 0.95
    if set(cuts) != {lo, hi} or terminal_matches < floor * terminal_columns:
        return None
    probes = outer_probes(
        wing[lo:hi], query[cuts[lo] : cuts[hi]], identity=matches / columns, floor=floor, mapq=mq
    )
    if not probes:
        return None
    cut = cuts[face] if trim else strict["cut"]
    if trim:
        tract2 = terminal(query[cut:] if left else query[:cut], "L" if left else "R")
        if not homologous_tract(tract, tract2):
            return None
    return dict(
        cut=cut,
        trim=trim,
        tract=tract,
        probes=probes,
        core=[lo, hi],
        oriented_core=[cuts[lo], cuts[hi]],
        identity=matches / columns,
        mapq=mq,
        strand=strand,
        cigar=cigar,
        query=[qs, qe],
        target=[ts, te],
    )


def _replacement_candidates(fields, names, seq, platform, edge, budget, source, pending, *, groups=None):
    from TandemTail import replacement_plan

    if groups is None:
        groups = defaultdict(lambda: defaultdict(list))
        for f in fields:
            gap, side, wing = names[f[5]]
            strict = project(f, seq, wing, side, edge, platform)
            groups[gap][side].append((f, wing, strict))
    for gap, sides in groups.items():
        if (
            not sides["L"]
            or not sides["R"]
            or all(a and a["clip_mode"] != "repeat_tail" for rows in sides.values() for _, _, a in rows)
        ):
            continue
        # At least one wing must have a tandem tract to produce a nonzero trim plan.
        if (
            _cached_terminal(sides["L"][0][1], "R")["status"] != "tract"
            and _cached_terminal(sides["R"][0][1], "L")["status"] != "tract"
        ):
            continue
        anchors = {
            k: [a for f, w, st in rows if (a := _core_anchor(f, seq, w, k, edge, platform, st))]
            for k, rows in sides.items()
        }
        for l in anchors["L"]:
            for r in anchors["R"]:
                n = r["cut"] - l["cut"]
                if (
                    l["strand"] != r["strand"]
                    or not (l["trim"] or r["trim"])
                    or n <= 0
                    or (budget is not None and n > budget)
                ):
                    continue
                if set((seq if l["strand"] == "+" else rc(seq))[l["cut"] : r["cut"]]) - set("ACGT"):
                    continue
                plan = replacement_plan(
                    sides["L"][0][1],
                    sides["R"][0][1],
                    seq,
                    l["strand"],
                    l["cut"],
                    r["cut"],
                    l["trim"],
                    r["trim"],
                    source={**source, "anchors": [l, r]},
                )
                pending[gap][plan["sha256"]] = plan


def _filter_repeat_tail_rows(found, alternatives):
    """Apply the baseline repeat-tail core-to-core replay filter in exact library order."""
    for gap, rows in found.items():
        plans = (alternatives or {}).get(gap, [])
        proven = {
            (
                p["source"]["id"],
                p["strand"],
                p["source"]["anchors"][0]["cut"] + p["left_trim"],
                p["source"]["anchors"][1]["cut"] - p["right_trim"],
            )
            for p in plans
        }
        rows[:] = [
            row
            for row in rows
            if not any(a.get("clip_mode") == "repeat_tail" for a in row["anchors"])
            or (row["id"], row["strand"], *(a["cut"] for a in row["anchors"])) in proven
        ]


def _has_same_side_overlap(read_hits, idx, ratio_num):
    """Return True if another same-side hit overlaps read_hits[idx] by >=50% with nmatch2 >= ratio_num/100 * nmatch."""
    qs1, qe1, nm1, _mq1, gap1, side1, _strand1, _ng1, _ov1, _sp1, _ql1, ts1, te1, _ident = read_hits[idx]
    qspan1 = qe1 - qs1
    if qspan1 <= 0:
        return False
    thresh = nm1 * ratio_num
    for j, h2 in enumerate(read_hits):
        if j == idx or h2[5] != side1:
            continue
        # Compete against same-side hits on other gaps or distinct repeat loci within the same wing,
        # without letting exact duplicate FASTA records (identical target placement) self-suppress.
        if h2[4] == gap1 and h2[11] == ts1 and h2[12] == te1:
            continue
        qs2, qe2, nm2 = h2[0], h2[1], h2[2]
        qspan2 = qe2 - qs2
        if qspan2 <= 0:
            continue
        ov = min(qe1, qe2) - max(qs1, qs2)
        if ov > 0 and ov * 2 >= min(qspan1, qspan2) and nm2 * 100 >= thresh:
            return True
    return False


def _accepts_kwarg(fn, name):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def _edge_candidate(name, record, platform, sides, budget):
    """A low-MAPQ molecule may nominate one unambiguous insert, never a trim."""
    pairs = {}
    for left in sides["L"]:
        for right in sides["R"]:
            a, b = left["cut"], right["cut"]
            if left["strand"] != right["strand"] or b <= a:
                continue
            key = a, b, left["strand"]
            if pairs and key not in pairs:
                return None  # competing copies, even if one exceeds the budget
            candidate = dict(anchors=[left, right])
            if not pairs or rank(candidate) > rank(pairs[key]):
                pairs[key] = candidate
    if not pairs:
        return None
    (a, b, strand), pair = next(iter(pairs.items()))
    if budget is not None and b - a > budget:
        return None
    seq, offset = record
    start, end = (a, b) if strand == "+" else (len(seq) - b, len(seq) - a)
    text = seq[start:end] if strand == "+" else rc(seq[start:end])
    if not re.fullmatch("[ACGT]+", text):
        return None
    return dict(id=name, platform=platform, start=start, end=end, strand=strand,
                seq=text, length=len(text), sha256=sha(text), anchors=pair["anchors"],
                record_offset=offset, molecule_sha256=sha(seq), molecule_length=len(seq),
                source_called_ppm=None, anchor_mode=EDGE_RESCUE)


def _map_edges(root, batch, gaps, wings, platform, edge, threads, parallel):
    # Full-length interior chains can suppress even secondary hits at -p 0.5.
    # Crop below the long repeat unit, then lift hits back to full wing coordinates.
    query = root / "edges.fa"
    records = {name: rec for g in gaps for name, rec in batch[g].items()}
    jobs, meta = [], {}
    for idx, side in enumerate("LR"):
        for i, g in enumerate(gaps):
            wing = wings[g][idx]
            piece = wing[-EDGE_WINDOW:] if side == "L" else wing[:EDGE_WINDOW]
            meta[f"e{i}{side}"] = (g, side, wing, piece)
        jobs.append((f"directbridge.{platform}.edge.{side}", root / f"{side}.fa", query,
                     root / f"{side}.paf", "map-" + platform,
                     ("--secondary=yes", "-N", "10", "-p", "0.5", "-c", "--eqx")))
    size = sum(len(k) + len(v[0]) + 3 for k, v in records.items())
    targets = sum(len(k) + len(v[3]) + 3 for k, v in meta.items())
    # Budget both side PAFs including up to ten secondary CIGARs per primary.
    token = _SCRATCH_BUDGET.reserve_blocking(root, targets + size + 2 * max(1 << 20, size * 4))
    hits = defaultdict(lambda: {"L": [], "R": []})
    try:
        with query.open("w") as out:
            for name in sorted(records):
                out.write(f">{name}\n{records[name][0]}\n")
        for _, target, *_ in jobs:
            with target.open("w") as out:
                for k, (_, side, _, piece) in meta.items():
                    if side == target.stem:
                        out.write(f">{k}\n{piece}\n")
        _run_minimap2_wave(jobs, threads, parallel=parallel, pre_reserved=token)
        for _, _, _, paf, *_ in jobs:
            with paf.open() as stream:
                for line in stream:
                    f = line.rstrip().split("\t")
                    name = f[0]
                    g, side, wing, piece = meta[f[5]]
                    if name not in batch[g]:
                        continue
                    shift = len(wing) - len(piece) if side == "L" else 0
                    f[6:9] = [len(wing), int(f[7]) + shift, int(f[8]) + shift]
                    anchor = project(f, records[name][0], wing, side, edge, platform, edge_rescue=True)
                    if anchor:
                        hits[g, name][side].append(anchor)
    finally:
        _SCRATCH_BUDGET.release(token)
    return hits


def _rescue_edges(found, libraries, wings, edge, budget, threads, work, parallel):
    """Only after *all* normal libraries: no remapping of solved gaps or pools."""
    if not libraries:
        return found
    excluded = {g for g, rows in found.items() if _has_usable_ordinary(rows)}
    for platform, batch in libraries:
        gaps = sorted(g for g, records in batch.items() if records and g not in excluded)
        if not gaps:
            continue
        with TemporaryDirectory(dir=work) as tmp:
            hits = _map_edges(Path(tmp), batch, gaps, wings, platform, edge, threads, parallel)
        for (g, name), sides in sorted(hits.items()):
            row = _edge_candidate(name, batch[g][name], platform, sides, budget)
            if row:
                found[g].append(row)
    return found


class _PolishPool(dict):
    """Per-platform, gap -> read ID -> (anchor score, FASTA record)."""

    def add(self, gap, candidates):
        bucket = self.setdefault(gap, {})
        for rid, score, record in candidates:
            if rid not in bucket or score > bucket[rid][0]:
                bucket[rid] = (score, record)
        if len(bucket) > MAX_POLISH_STAGE1_PER_GAP:
            scores = {rid: row[0] for rid, row in bucket.items()}
            _prune_top_k_dict(scores, MAX_POLISH_STAGE1_PER_GAP)
            self[gap] = {rid: bucket[rid] for rid in scores}

    def merge(self, other):
        for gap, rows in other.items():
            self.add(gap, ((rid, *row) for rid, row in rows.items()))


def _polish_records(pool, active, excluded):
    if isinstance(pool, _PolishPool):
        records = {rid: record for gap in active
                   for rid, (_, record) in pool.get(gap, {}).items()
                   if rid not in excluded.get(gap, ())}
        # Restore source order even when nominations arrived from multiple
        # gaps, strands or parallel PAF chunks.
        return dict(sorted(records.items(), key=lambda row: (row[1][1], row[0])))
    # Legacy flat callers provide no locus or scores. Bound their union too,
    # preferring longer potential spans and stable IDs over arrival order.
    cap = MAX_POLISH_STAGE1_PER_GAP * len(active)
    if len(pool) <= cap:
        return pool
    eligible = (rid for rid in pool if any(rid not in excluded.get(g, ()) for g in active))
    top = heapq.nsmallest(cap, eligible, key=lambda rid: (-len(pool[rid][0]), rid))
    return {rid: pool[rid] for rid in top}


def scan(
    pool,
    wings,
    platform,
    edge,
    budget,
    threads,
    work,
    *,
    baseline=None,
    alternatives=None,
    parallel=True,
    paf_out=None,
    _defer_repeat_tail_filter=False,
    _cancel=None,
    _polish_candidates=None,
    _edge_pending=None,
    _thread_pool=None,
):
    """Combined-LR Pass-1 screen + side-independent Pass-2 mapping + HOR & negative-gap resolution."""
    found = defaultdict(list)
    pending = defaultdict(dict)
    if not wings:
        return found
    # Validate broker configuration upfront (fail closed on blank/invalid config).
    broker = _BrokerClient.from_env()
    preset = {"external": "asm20", "ont": "map-ont", "hifi": "map-hifi"}[platform]

    # scan_libraries binds this budget reader to a library index (platforms
    # and even input paths need not be unique). Standalone scans stay fixed.
    def current_budget():
        return _thread_pool() if _thread_pool is not None else max(1, int(threads))

    with TemporaryDirectory(dir=work) as tmp:
        tmp_dir = Path(tmp)
        targets = {
            "L": tmp_dir / "wings_L.fa",
            "R": tmp_dir / "wings_R.fa",
            "LR": tmp_dir / "wings_LR.fa",
        }
        names = {}
        for i, (gap, pair) in enumerate(sorted(wings.items())):
            for side, seq in zip("LR", pair):
                key = f"w{i}{side}"
                names[key] = (gap, side, seq)
        side_target_bases = {"L": 0, "R": 0, "LR": 0}
        side_target_counts = {"L": 0, "R": 0, "LR": 0}
        for side in ("L", "R"):
            with targets[side].open("w") as out:
                for key, (gap, s, seq) in names.items():
                    if s == side:
                        out.write(f">{key}\n{seq}\n")
                        side_target_bases[side] += len(seq)
                        side_target_counts[side] += 1
        with targets["LR"].open("w") as out:
            for key, (_gap, _s, seq) in names.items():
                out.write(f">{key}\n{seq}\n")
        side_target_bases["LR"] = side_target_bases["L"] + side_target_bases["R"]
        side_target_counts["LR"] = side_target_counts["L"] + side_target_counts["R"]
        base_single_part_ok = side_target_bases["LR"] <= SINGLE_PART_TARGET_MAX_BASES
        exe_key = str(Path(shutil.which("minimap2") or "").resolve()) if shutil.which("minimap2") else ""
        qualified_single_part = {}

        def _is_single_part(p_name, extra_args, side):
            key = (exe_key, p_name, tuple(extra_args), side)
            if key not in qualified_single_part:
                qualified_single_part[key] = (
                    base_single_part_ok
                    and _verify_single_part_target(
                        targets[side],
                        side_target_counts[side],
                        side_target_bases[side],
                        p_name,
                        extra_args,
                        tmp_dir,
                        broker=broker,
                        cancel=_cancel,
                    )
                )
            return qualified_single_part[key]

        # Pass 1: single combined wings_LR.fa pass so each multi-100 GB read pool is scanned ONCE.
        # Retain up to 10 secondary chains (-p 0.2) so reads spanning adjacent <=101 kb interior
        # contigs (shared w{i}R/w{i+1}L), paralogous wings, or negative-gap overlapping L/R wings
        # emit all qualifying hits; query-interval-local same-side competition then filters candidates
        # before Pass 2 evaluates wings_L.fa and wings_R.fa independently for exact L/R MAPQ semantics.
        p1_extra = ("--secondary=yes", "-N", "10", "-p", "0.2")
        pass1_chunks = None
        thread_budget = current_budget()
        if parallel and base_single_part_ok and thread_budget >= QUERY_CHUNK_MIN_THREADS:
            pool_bytes = _stat_file_bytes(pool)
            p1_eligible = pool_bytes >= QUERY_CHUNK_MIN_BASES and (
                platform == "external" or pool_bytes <= QUERY_CHUNK_MAX_READ_POOL_BYTES
            )
            if p1_eligible and _is_single_part(preset, p1_extra, "LR"):
                if platform == "external":
                    pass1_chunks = _plan_whole_record_chunks_from_fasta(
                        pool,
                        max_chunks=min(QUERY_CHUNK_MAX_CHUNKS, thread_budget // 2),
                        min_bases=QUERY_CHUNK_MIN_BASES,
                        tmp_dir=tmp_dir,
                        prefix="p1q",
                        n_outputs=1,
                        has_cigar=False,
                    )
                else:
                    pass1_chunks = _plan_whole_record_chunks_from_fasta(
                        pool,
                        max_chunks=min(QUERY_CHUNK_READ_MAX_CHUNKS, thread_budget // (4 if thread_budget >= 8 else 2)),
                        min_bases=QUERY_CHUNK_MIN_BASES,
                        tmp_dir=tmp_dir,
                        prefix="p1q",
                        max_file_bytes=QUERY_CHUNK_MAX_READ_POOL_BYTES,
                        min_mean_bp=QUERY_CHUNK_READ_MIN_MEAN_BP,
                        n_outputs=1,
                        has_cigar=False,
                    )

        p1_jobs = []
        p1_chunk_pafs = []
        screen_lr_paf = tmp_dir / "screen_LR.paf"
        if pass1_chunks is not None:
            for ci, cpath in enumerate(pass1_chunks["chunk_paths"]):
                cpaf = tmp_dir / f"screen_LR_c{ci}.paf"
                p1_chunk_pafs.append(cpaf)
                p1_jobs.append(
                    (
                        f"directbridge.{platform}.pass1.LR.c{ci}",
                        targets["LR"],
                        cpath,
                        cpaf,
                        preset,
                        p1_extra,
                    )
                )
        else:
            p1_jobs.append(
                (
                    f"directbridge.{platform}.pass1.LR",
                    targets["LR"],
                    pool,
                    screen_lr_paf,
                    preset,
                    p1_extra,
                )
            )

        p1_chunk_res = pass1_chunks["scratch_token"] if pass1_chunks is not None else None
        p1_wave_res = None
        p1_hits_by_read = defaultdict(list)
        edge_near_by_read = defaultdict(lambda: defaultdict(dict))
        one_side_cap = max(0, int(MAX_ONE_SIDE_STRONG_PER_WING))
        one_side_by_wing = defaultdict(dict)
        collect_polish = _polish_candidates is not None and platform != "external"
        polish_cap = max(0, int(MAX_POLISH_CANDIDATES_PER_GAP))
        polish_side_cap = max(1, polish_cap // 2) if polish_cap > 0 else 0
        polish_hints_by_wing = defaultdict(dict) if collect_polish else None
        try:
            p1_wave_res = _run_minimap2_wave(
                p1_jobs,
                current_budget(),
                parallel=parallel,
                is_chunked=pass1_chunks is not None,
                cancel=_cancel,
                pre_reserved=p1_chunk_res,
                return_reservation=True,
            )
            if pass1_chunks is not None:
                _merge_chunk_pafs(
                    p1_chunk_pafs,
                    screen_lr_paf,
                    pass1_chunks["name_to_ordinal"],
                )

            demux_paf = {"L": [], "R": []} if paf_out is not None else None
            if paf_out is not None:
                paf_out[screen_lr_paf.name] = screen_lr_paf.read_bytes()
            with screen_lr_paf.open() as stream:
                for line in stream:
                    f = line.rstrip().split("\t")
                    qname = f[0]
                    qlen, qs, qe = int(f[1]), int(f[2]), int(f[3])
                    strand = f[4]
                    tname = f[5]
                    tlen, ts, te = int(f[6]), int(f[7]), int(f[8])
                    nmatch = int(f[9])
                    mq = int(f[11])
                    span = min(qe - qs, te - ts)
                    gap, side, _ = names[tname]
                    if demux_paf is not None:
                        demux_paf[side].append(line.encode("utf-8"))
                    if 0 <= mq < 255 and span >= 500:
                        near_gap = (tlen - te <= edge) if side == "L" else (ts <= edge)
                        overhang = (
                            (qlen - qe if strand == "+" else qs)
                            if side == "L"
                            else (qs if strand == "+" else qlen - qe)
                        )
                        p1_min_span = (
                            1800
                            if tlen >= 3500
                            else (max(500, int(0.45 * tlen)) if tlen >= 1000 else 1800)
                        )
                        ident = (nmatch * 10000) // max(1, int(f[10]))
                        if span >= p1_min_span:
                            p1_hits_by_read[qname].append(
                                (qs, qe, nmatch, mq, gap, side, strand, near_gap, overhang, span, qlen, ts, te, ident)
                            )
                        if (
                            platform != "external"
                            and near_gap
                            and span >= 2800
                            and overhang >= 2800
                        ):
                            edge_clip = (tlen - te) if side == "L" else ts
                            side_score = (min(span, EDGE_WINDOW), ident, -edge_clip, span, mq)
                            gs_bucket = edge_near_by_read[qname][(gap, strand)]
                            prev = gs_bucket.get(side)
                            if prev is None or side_score > prev:
                                gs_bucket[side] = side_score
                        if (
                            collect_polish
                            and polish_side_cap > 0
                            and mq >= 20
                            and near_gap
                            and overhang >= 500
                        ):
                            _record_top_k(
                                polish_hints_by_wing[(gap, side)],
                                qname,
                                (overhang, mq, span),
                                polish_side_cap,
                            )
            if demux_paf is not None:
                paf_out["screen_L.paf"] = b"".join(demux_paf["L"])
                paf_out["screen_R.paf"] = b"".join(demux_paf["R"])
        finally:
            for p in (screen_lr_paf, *p1_chunk_pafs):
                try:
                    p.unlink()
                except OSError:
                    pass
            if pass1_chunks is not None:
                for p in pass1_chunks["chunk_paths"]:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            _SCRATCH_BUDGET.release(p1_wave_res)
            _SCRATCH_BUDGET.release(p1_chunk_res)

        # Preserve deterministic Top-MAX_EDGE_READS dual-edge nominations *before*
        # same-side competition can discard every low-MAPQ copy. Ranking uses only
        # flank span/identity/clip tightness (never insert length or qlen) so high-
        # coverage WGS libraries stay bounded without failing closed.
        edge_buckets = defaultdict(dict)
        for qname, gs_map in edge_near_by_read.items():
            paired = [
                (g, sides)
                for (g, _), sides in gs_map.items()
                if "L" in sides and "R" in sides
            ]
            if len(paired) != 1:
                continue
            gap, sides = paired[0]
            l_sc, r_sc = sides["L"], sides["R"]
            pair_score = (
                min(l_sc[0], r_sc[0]),
                min(l_sc[1], r_sc[1]),
                l_sc[2] + r_sc[2],
                l_sc[3] + r_sc[3],
                min(l_sc[4], r_sc[4]),
            )
            _record_top_k(edge_buckets[gap], qname, pair_score, MAX_EDGE_READS)
        edge_near_by_read.clear()

        edge_ids = {}
        for gap, bucket in edge_buckets.items():
            _prune_top_k_dict(bucket, MAX_EDGE_READS)
            if bucket:
                edge_ids[gap] = set(bucket)
        edge_buckets.clear()

        dual_side_hits = set()
        dual_buckets = defaultdict(dict)
        dual_cap = MAX_DUAL_CANDIDATES_PER_GAP_STRAND
        for qname, read_hits in p1_hits_by_read.items():
            best_flanks = defaultdict(dict)
            for idx, h in enumerate(read_hits):
                _qs, _qe, _nm, mq, gap, side, strand, near_gap, overhang, span, qlen, _ts, _te, ident = h
                strong = mq >= 20 or not _has_same_side_overlap(read_hits, idx, 85)
                if mq >= 10 or strong:
                    # Strong beats merely qualified, even at lower MAPQ. Thus
                    # keeping one hit per side preserves the original OR test.
                    sides = best_flanks[gap, strand]
                    flank = (strong, mq, span, ident)
                    if flank > sides.get(side, ()):
                        sides[side] = flank
                if (
                    platform != "external"
                    and one_side_cap > 0
                    and span >= 4500
                    and qlen >= 12000
                    and near_gap
                    and overhang >= 4500
                ):
                    if mq >= 45 or (strong and not _has_same_side_overlap(read_hits, idx, 70)):
                        _record_top_k(
                            one_side_by_wing[(gap, side)],
                            qname,
                            (mq, overhang, span, qlen),
                            one_side_cap,
                        )
            for key, sides in best_flanks.items():
                left, right = sides.get("L"), sides.get("R")
                if not left or not right or not (left[0] or right[0]):
                    continue
                if platform == "external":
                    dual_side_hits.add(qname)
                    continue
                # Rank every supported locus independently, without query
                # length, overhang or distance between query intervals.
                l_strong, l_mq, l_span, l_ident = left
                r_strong, r_mq, r_span, r_ident = right
                score = (
                    l_strong and r_strong,
                    min(l_mq, r_mq), max(l_mq, r_mq),
                    min(l_span, r_span), l_span + r_span,
                    l_ident + r_ident,
                )
                _record_top_k(dual_buckets[key], qname, score, dual_cap)
        p1_hits_by_read.clear()
        # Keep the locus/score until Pass 2 has identified bridge molecules
        # (already used separately and ineligible for additional polishing).
        ranked_polish = collect_polish and isinstance(_polish_candidates, _PolishPool)
        nominations = defaultdict(dict)
        for (gap, _strand), bucket in dual_buckets.items():
            _prune_top_k_dict(bucket, dual_cap)
            dual_side_hits.update(bucket)
            if ranked_polish:
                for rid, score in bucket.items():
                    # Compare weaker-flank MAPQ against single-flank MAPQ;
                    # prefer dual support on ties, then the original rank.
                    rank_key = (score[1], 2, *score)
                    nominations[gap][rid] = max(nominations[gap].get(rid, ()), rank_key)
        dual_buckets.clear()

        one_side_strong = set()
        for (gap, _side), bucket in one_side_by_wing.items():
            _prune_top_k_dict(bucket, one_side_cap)
            one_side_strong.update(bucket)
            if ranked_polish:
                for rid, score in bucket.items():
                    rank_key = (score[0], 1, *score[1:])
                    nominations[gap][rid] = max(nominations[gap].get(rid, ()), rank_key)
        one_side_by_wing.clear()

        dual_ids = dual_side_hits | one_side_strong
        polish_hint_ids = set()
        if polish_hints_by_wing is not None:
            for (gap, _side), bucket in polish_hints_by_wing.items():
                _prune_top_k_dict(bucket, polish_side_cap)
                polish_hint_ids.update(bucket)
                if ranked_polish:
                    for rid, (overhang, mq, span) in bucket.items():
                        score = (mq, 0, overhang, span)
                        nominations[gap][rid] = max(nominations[gap].get(rid, ()), score)
            polish_hints_by_wing.clear()

        edge_batch = {} if _edge_pending is None else _edge_pending
        rescue_ids = {name for ids in edge_ids.values() for name in ids}
        extract_ids = dual_ids | polish_hint_ids | rescue_ids
        if not extract_ids:
            return found

        # Fast extraction: O(1) .fai seeks when a fresh validated index exists, else chunked
        # binary '\n>' scan skipping decode/copy of 99.9% non-matching records.
        extracted_records = _extract_fasta_records(
            pool, extract_ids, check_duplicate_ids=dual_ids | rescue_ids
        )
        if collect_polish and not ranked_polish:  # legacy flat scan output
            if rescue_ids - dual_ids - polish_hint_ids:
                _polish_candidates.update((k, rec) for k, rec in extracted_records.items()
                                          if k in dual_ids or k in polish_hint_ids)
            else:
                _polish_candidates.update(extracted_records)
        for gap, ids in edge_ids.items():
            edge_batch[gap] = {name: extracted_records[name] for name in ids}

        def finish():
            if ranked_polish:
                for gap, scores in nominations.items():
                    used = {r["id"] for r in found.get(gap, ())}
                    _polish_candidates.add(gap, (
                        (rid, score, extracted_records[rid]) for rid, score in scores.items()
                        if rid not in used and rid in extracted_records
                    ))
            if _edge_pending is not None or not edge_batch:
                return found
            return _rescue_edges(found, [(platform, edge_batch)], wings, edge, budget, current_budget(), work, parallel)

        if not dual_ids:
            return finish()
        dual_records = {
            name: extracted_records[name]
            for name in extracted_records
            if name in dual_ids
        }

        # Pass 2: exact base-level CIGAR (--eqx) on candidate subset.
        # For ONT, run both map-ont and asm20 so divergent satellite chaining in map-ont
        # never suppresses a high-identity (>=95%) HOR-specific haplotype anchor.
        # Bound asm20 chaining gap (-g 2000) and DP bandwidth (-r 500,2000) so repeat-rich
        # wings cannot trigger asm20's default 100 kb banded DP.
        presets_pass2 = [preset, "asm20"] if platform == "ont" else [preset]
        p2_extra_base = ("--secondary=no", "-c", "--eqx")
        p2_extra_asm20 = ("--secondary=no", "-c", "--eqx", "-g", "2000", "-r", "500,2000")

        def p2_extra_for(p2_name):
            return p2_extra_asm20 if p2_name == "asm20" else p2_extra_base

        subset = tmp_dir / "dual.fa"
        dual_bytes = sum(len(name) + len(seq) + 3 for name, (seq, _off) in dual_records.items())
        p2_wave_est = len(presets_pass2) * 2 * max(1024 * 1024, int(dual_bytes * 0.35))
        dual_and_p2_res = _SCRATCH_BUDGET.reserve_blocking(
            tmp_dir,
            dual_bytes + p2_wave_est,
            cancel=_cancel,
        )
        pass2_chunks = None
        p2_chunk_res = None
        p2_chunk_pafs = {}
        hits = defaultdict(list)
        try:
            with subset.open("w") as out:
                for name, (seq, _offset) in dual_records.items():
                    out.write(f">{name}\n{seq}\n")

            thread_budget = current_budget()
            if parallel and base_single_part_ok and thread_budget >= QUERY_CHUNK_MIN_THREADS and len(dual_records) >= 2:
                total_dual_bases = sum(len(seq) for seq, _ in dual_records.values())
                if total_dual_bases >= QUERY_CHUNK_MIN_BASES and all(
                    _is_single_part(p2, p2_extra_for(p2), side) for p2 in presets_pass2 for side in ("L", "R")
                ):
                    base_jobs = len(presets_pass2) * 2
                    max_p2_chunks = min(QUERY_CHUNK_MAX_CHUNKS, thread_budget // 2)
                    pass2_chunks = _plan_whole_record_chunks_from_records(
                        dual_records,
                        max_chunks=max_p2_chunks,
                        min_bases=QUERY_CHUNK_MIN_BASES,
                        tmp_dir=tmp_dir,
                        prefix="p2q",
                        n_outputs=base_jobs,
                        has_cigar=True,
                        already_reserved_bytes=p2_wave_est,
                    )
                    if pass2_chunks is not None:
                        p2_chunk_res = pass2_chunks["scratch_token"]

            # Interleave independent L/R jobs for each LPT bin. Only dispatch
            # changes; PAF reduction below remains in preset/side/ordinal order.
            p2_jobs = []
            queries = pass2_chunks["chunk_paths"] if pass2_chunks is not None else [subset]
            for p2 in presets_pass2:
                for ci, query in enumerate(queries):
                    for side in ("L", "R"):
                        attempt = f"directbridge.{platform}.pass2.{p2}.{side}"
                        stem = f"align_{p2}_{side}"
                        if pass2_chunks is not None:
                            attempt += f".c{ci}"
                            stem += f"_c{ci}"
                        paf = tmp_dir / f"{stem}.paf"
                        if pass2_chunks is not None:
                            p2_chunk_pafs.setdefault((p2, side), []).append(paf)
                        p2_jobs.append((attempt, targets[side], query, paf, p2, p2_extra_for(p2)))

            _run_minimap2_wave(
                p2_jobs,
                current_budget(),
                parallel=parallel,
                is_chunked=pass2_chunks is not None,
                cancel=_cancel,
                pre_reserved=dual_and_p2_res,
                return_reservation=False,
            )
            if pass2_chunks is not None:
                for p2 in presets_pass2:
                    for side in ("L", "R"):
                        _merge_chunk_pafs(
                            p2_chunk_pafs[(p2, side)],
                            tmp_dir / f"align_{p2}_{side}.paf",
                            pass2_chunks["name_to_ordinal"],
                        )

            # Reduce Pass 2 in exact original preset then L/R then PAF line order.
            for p2 in presets_pass2:
                for side in ("L", "R"):
                    paf = tmp_dir / f"align_{p2}_{side}.paf"
                    if paf_out is not None:
                        paf_out[paf.name] = paf.read_bytes()
                    with paf.open() as stream:
                        for line in stream:
                            f = line.rstrip().split("\t")
                            mq = int(f[11])
                            if not (20 <= mq < 255):
                                continue
                            qs, qe = int(f[2]), int(f[3])
                            tlen, ts, te = int(f[6]), int(f[7]), int(f[8])
                            if min(qe - qs, te - ts) < 1800:
                                continue
                            clip = (tlen - te) if side == "L" else ts
                            if clip > MAX_REPEAT_CLIP:
                                continue
                            hits[f[0]].append(f)
        finally:
            for p2 in presets_pass2:
                for side in ("L", "R"):
                    for p in (tmp_dir / f"align_{p2}_{side}.paf", *p2_chunk_pafs.get((p2, side), ())):
                        try:
                            p.unlink()
                        except OSError:
                            pass
            if pass2_chunks is not None:
                for p in pass2_chunks["chunk_paths"]:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            try:
                subset.unlink()
            except OSError:
                pass
            _SCRATCH_BUDGET.release(p2_chunk_res)
            _SCRATCH_BUDGET.release(dual_and_p2_res)

        grouped_by_mol = {}
        collect_alt = bool(baseline and alternatives is not None)
        for name, (seq, _offset) in dual_records.items():
            grouped = defaultdict(lambda: defaultdict(list))
            raw_groups = defaultdict(lambda: defaultdict(list)) if collect_alt else None
            fields = hits.pop(name, [])
            for f in fields:
                gap, side, wing = names[f[5]]
                anchor = project(f, seq, wing, side, edge, platform)
                if collect_alt:
                    raw_groups[gap][side].append((f, wing, anchor))
                if anchor and (anchor['clip_mode']!='repeat_tail' or _exact_projected_tail(anchor,seq,wing,side)):
                    grouped[gap][side].append(anchor)
            if collect_alt and raw_groups:
                _replacement_candidates(
                    (),
                    names,
                    seq,
                    platform,
                    edge,
                    budget,
                    dict(id=name, platform=platform, record_offset=_offset),
                    pending,
                    groups=raw_groups,
                )
            for gap, sides in grouped.items():
                for side_idx, side in enumerate("LR"):
                    if sides[side]:
                        sides[side] = _prune_dominated_anchors(
                            _dedup_side_anchors(sides[side]), side, len(wings[gap][side_idx])
                        )
            grouped_by_mol[name] = grouped

        # Pass 2B (Asymmetric unique-to-HOR terminal 10 kb window recovery):
        # When one side of a gap is a >50 kb pericentromeric HOR array (causing 50 kb wing
        # alignments to chain divergent paralogous monomers at MAPQ < 20), if a molecule
        # already has a strong unique outer anchor on the opposite side (bp >= 5000, MAPQ >= 45,
        # identity >= 0.96, clip <= edge), test the 10 kb gap-edge HOR window with asm20 across all gaps.
        hor_queries = defaultdict(set)  # side -> set of molecule names
        gaps_with_dual = {
            gap
            for grouped in grouped_by_mol.values()
            for gap, sides in grouped.items()
            if sides["L"] and sides["R"]
        }
        for name, grouped in grouped_by_mol.items():
            for gap, sides in grouped.items():
                if gap in gaps_with_dual:
                    continue
                for strong_side, missing_side in (("L", "R"), ("R", "L")):
                    if sides[strong_side] and not sides[missing_side]:
                        if any(
                            a["bp"] >= 5000
                            and a["mapq"] >= 45
                            and a["identity"] >= 0.96
                            and a["clip"] <= edge
                            and a["clip_mode"] != "repeat_tail"
                            for a in sides[strong_side]
                        ):
                            hor_queries[missing_side].add(name)

        hor_window_bp = edge + 10000
        hor_entries = []
        hor_jobs = []
        for missing_side, qnames in hor_queries.items():
            if not qnames:
                continue
            hor_target = tmp_dir / f"wings_10k_{missing_side}.fa"
            hor_sub = tmp_dir / f"dual_10k_{missing_side}.fa"
            hor_meta = {}
            side_idx = 0 if missing_side == "L" else 1
            with hor_target.open("w") as out:
                for i, (gap, pair) in enumerate(sorted(wings.items())):
                    full_wing = pair[side_idx]
                    sub_wing = full_wing[-hor_window_bp:] if missing_side == "L" else full_wing[:hor_window_bp]
                    win_offset = (len(full_wing) - len(sub_wing)) if missing_side == "L" else 0
                    key = f"h{i}{missing_side}"
                    hor_meta[key] = (gap, full_wing, sub_wing, win_offset)
                    out.write(f">{key}\n{sub_wing}\n")
            with hor_sub.open("w") as out:
                for qn in sorted(qnames):
                    out.write(f">{qn}\n{dual_records[qn][0]}\n")
            hor_paf = tmp_dir / f"align_10k_{missing_side}.paf"
            hor_entries.append((missing_side, qnames, hor_meta, side_idx, hor_paf))
            hor_jobs.append(
                (
                    f"directbridge.{platform}.pass2b.10k.{missing_side}",
                    hor_target,
                    hor_sub,
                    hor_paf,
                    "asm20",
                    p2_extra_for("asm20"),
                )
            )
        hor_res = None
        try:
            hor_res = _run_minimap2_wave(
                hor_jobs,
                current_budget(),
                parallel=parallel,
                cancel=_cancel,
                return_reservation=True,
            )
            for missing_side, qnames, hor_meta, side_idx, hor_paf in hor_entries:
                if paf_out is not None:
                    paf_out[hor_paf.name] = hor_paf.read_bytes()
                with hor_paf.open() as stream:
                    for line in stream:
                        f = line.rstrip().split("\t")
                        mq = int(f[11])
                        if not (20 <= mq < 255):
                            continue
                        qn = f[0]
                        seq, _ = dual_records[qn]
                        gap, full_wing, sub_wing, win_offset = hor_meta[f[5]]
                        if gap in gaps_with_dual:
                            continue
                        opposite = "R" if missing_side == "L" else "L"
                        if not any(
                            a["bp"] >= 5000
                            and a["mapq"] >= 45
                            and a["identity"] >= 0.96
                            and a["clip"] <= edge
                            and a["clip_mode"] != "repeat_tail"
                            and a["strand"] == f[4]
                            for a in grouped_by_mol[qn][gap][opposite]
                        ):
                            continue
                        # Translate 10 kb window coordinates back to full_wing coordinates so
                        # CIGAR & anchor offsets remain 100% consistent with full_wing.
                        f_full = list(f)
                        f_full[6] = str(len(full_wing))
                        f_full[7] = str(int(f[7]) + win_offset)
                        f_full[8] = str(int(f[8]) + win_offset)
                        anchor = project(f_full, seq, full_wing, missing_side, edge, platform)
                        if (
                            anchor
                            and anchor["bp"] >= 4500
                            and anchor["identity"] >= 0.96
                            and anchor["clip"] <= edge
                            and anchor["clip_mode"] != "repeat_tail"
                        ):
                            grouped_by_mol[qn][gap][missing_side].append(anchor)
                for qn in qnames:
                    for gap, sides in grouped_by_mol[qn].items():
                        if sides[missing_side]:
                            sides[missing_side] = _prune_dominated_anchors(
                                _dedup_side_anchors(sides[missing_side]), missing_side, len(wings[gap][side_idx])
                            )
        finally:
            for missing_side, _qnames, _hor_meta, _side_idx, hor_paf in hor_entries:
                for p in (hor_paf, tmp_dir / f"dual_10k_{missing_side}.fa", tmp_dir / f"wings_10k_{missing_side}.fa"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
            _SCRATCH_BUDGET.release(hor_res)

        for name, (seq, offset) in dual_records.items():
            grouped = grouped_by_mol.get(name, {})
            for gap, sides in grouped.items():
                pairs = {}
                for l in sides["L"]:
                    for r in sides["R"]:
                        a, b = l["cut"], r["cut"]
                        strand = l["strand"]
                        if (
                            strand != r["strand"]
                            or b == a
                            or budget is not None
                            and max(0, b - a) > budget
                        ):
                            continue
                        lo, hi = sorted((a, b))
                        text = (
                            seq[lo:hi]
                            if strand == "+"
                            else rc(seq[len(seq) - hi : len(seq) - lo])
                        )
                        if not re.fullmatch("[ACGT]+", text):
                            continue
                        right_trim = None
                        left_overlap = None
                        if b < a:
                            if (
                                l.get("clip_mode") == "repeat_tail"
                                or r.get("clip_mode") == "repeat_tail"
                            ):
                                continue
                            if (
                                a - b <= edge
                                and wings[gap][0].endswith(text)
                                and wings[gap][1].startswith(text)
                            ):
                                pass
                            elif a - b <= MAX_NEGATIVE_GAP_OVERLAP:
                                r_trim = _project_donor_to_right_wing(a, r, len(seq))
                                l_pos = _project_donor_to_left_wing(b, l, len(seq))
                                l_ov = (len(wings[gap][0]) - l_pos) if l_pos is not None else None
                                if (
                                    r_trim is None
                                    or l_ov is None
                                    or not (500 <= r_trim <= len(wings[gap][1]))
                                    or not (500 <= l_ov <= len(wings[gap][0]))
                                    or not verified_original_overlap(
                                        wings[gap][0], wings[gap][1], r_trim, l_ov
                                    )
                                ):
                                    continue
                                right_trim = r_trim
                                left_overlap = l_ov
                            else:
                                continue
                        start, end = (
                            (min(a, b), max(a, b))
                            if strand == "+"
                            else (len(seq) - max(a, b), len(seq) - min(a, b))
                        )
                        c = dict(
                            id=name,
                            platform=platform,
                            start=start,
                            end=end,
                            strand=strand,
                            seq=text,
                            length=b - a,
                            **(
                                {"right_trim": right_trim, "left_overlap": left_overlap}
                                if right_trim is not None
                                else {}
                            ),
                            sha256=sha(text),
                            anchors=[l, r],
                            **(
                                {"record_offset": offset}
                                if platform == "external"
                                else {
                                    "record_offset": offset,
                                    "molecule_sha256": sha(seq),
                                    "molecule_length": len(seq),
                                }
                            ),
                            source_called_ppm=(
                                10**6 * (len(seq) - seq.count("N")) // len(seq)
                            )
                            if platform == "external"
                            else None,
                        )
                        key = (a, b, strand)
                        if key not in pairs or rank(c) > rank(pairs[key]):
                            pairs[key] = c
                # Anti-chimera guardrail: if a verified negative-gap overlap exists on this
                # molecule, never prefer an ectopic positive insertion on the same molecule.
                neg_pairs = {k: v for k, v in pairs.items() if v["length"] < 0}
                if len(neg_pairs) == 1 and len(pairs) > 1:
                    pairs = neg_pairs
                if len(pairs) == 1:
                    found[gap].append(next(iter(pairs.values())))
    if pending:
        from TandemTail import genomic_unique, placed, seal
        from FamilyTools import content_hash

        words = {
            w
            for plans in pending.values()
            for plan in plans.values()
            for a in plan["source"]["anchors"]
            for _, w in a["probes"]
        }
        unique = genomic_unique(baseline, words)
        baseline_hash = content_hash(baseline)
        for gap, plans in pending.items():
            for plan in plans.values():
                anchors = plan["source"]["anchors"]
                if all(placed(a["probes"], unique) for a in anchors):
                    for a in anchors:
                        a["unique_probes"] = [w for _, w in a["probes"] if w in unique]
                    plan["source"]["baseline_sha256"] = baseline_hash
                    plan.pop("sha256")
                    plan["sha256"] = seal(plan)
                    alternatives.setdefault(gap, []).append(plan)
    if baseline and not _defer_repeat_tail_filter:
        # A byte-identical projected tail can still preserve both originals,
        # but only retain it in a full-baseline run if the core-to-core replay
        # certified the same molecule and both *physical* cuts. A changed-tail
        # alternative is never fed into the ordinary winner selection.
        _filter_repeat_tail_rows(found, alternatives)
    if platform == "external" and found:
        display_ids = _load_external_display_ids(pool)
        if display_ids:
            for rows in found.values():
                for cand in rows:
                    label = display_ids.get(cand.get("id"))
                    if label:
                        cand["display_id"] = label
    return finish()


def _load_external_display_ids(pool_path):
    """Best-effort map from anonymized external pool IDs to '<dataset>:<contig>' via sibling receipt JSON."""
    if not pool_path:
        return {}
    try:
        resolved = Path(pool_path).resolve()
        parent = resolved.parent
        stem = resolved.stem
        if not parent.is_dir():
            return {}
        fallback = {}
        for receipt in sorted(parent.glob("*.json")):
            if not receipt.is_file():
                continue
            try:
                data = json.loads(receipt.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            members = data.get("members")
            if not isinstance(members, dict):
                continue
            has_sha = "sha256" in data and data["sha256"] is not None
            if has_sha and str(data["sha256"]) != stem:
                continue
            labels = {}
            for key, meta in members.items():
                if not isinstance(key, str) or not isinstance(meta, dict):
                    continue
                ds = meta.get("dataset")
                ctg = meta.get("contig")
                if isinstance(ds, str) and ds.strip() and isinstance(ctg, str) and ctg.strip():
                    labels[key] = f"{ds.strip()}:{ctg.strip()}"
            if not labels:
                continue
            if has_sha:
                return labels
            if not fallback:
                fallback = labels
        return fallback
    except (OSError, ValueError, TypeError):
        return {}


def _exact_projected_tail(anchor, seq, wing, side):
    oriented = seq if anchor["strand"] == "+" else rc(seq)
    c = anchor["cut"]
    n = anchor["clip"]
    return oriented[c - n : c] == wing[-n:] if side == "L" else oriented[c : c + n] == wing[:n]


def summary(c):
    return {k: v for k, v in c.items() if k != "seq"}


def external_winners(found):
    """Maximum-cardinality, then maximum-weight bipartite allocation. Sorted IDs break ties."""
    # Independent competition components avoid a dense whole-genome matrix.
    by_id = defaultdict(set)
    for gap, rows in found.items():
        for c in rows:
            by_id[c["id"]].add(gap)
    pending = set(found)
    result = {}
    while pending:
        todo = [min(pending)]
        component = set()
        ids = set()
        while todo:
            g = todo.pop()
            if g in component:
                continue
            component.add(g)
            pending.discard(g)
            for c in found[g]:
                if c["id"] not in ids:
                    ids.add(c["id"])
                    todo.extend(by_id[c["id"]] - component)
        gaps = sorted(component)
        ids = sorted(ids)
        lookup = {(g, c["id"]): c for g in gaps for c in found[g]}
        # Successive minimum-cost augmenting paths; reverse edges can reassign
        # a previous winner. Integer costs avoid platform-dependent float ties.
        edges = {}
        max_bp = max(rank(c)[1] for c in lookup.values())
        for key, c in sorted(lookup.items()):
            identity, bp, mq = rank(c)
            edges[key] = (
                round(identity * 10**6)
                * (1 + len(gaps) * max_bp * (1 + len(gaps) * 510))
                + bp * (1 + len(gaps) * 510)
                + mq
            ) * (1 + len(gaps) * 10**6) + c.get("source_called_ppm", 0)
        match = {}
        owned = {}
        while True:
            dist = {("g", g): 0 for g in gaps if g not in match}
            prev = {}
            for _ in range(len(gaps) + len(ids)):
                changed = False
                for (g, k), weight in edges.items():
                    a, b, cost = (
                        (("c", k), ("g", g), weight)
                        if match.get(g) == k
                        else (("g", g), ("c", k), -weight)
                    )
                    if a in dist and (b not in dist or dist[b] > dist[a] + cost):
                        dist[b] = dist[a] + cost
                        prev[b] = a
                        changed = True
                if not changed:
                    break
            ends = [
                (dist["c", k], k) for k in ids if k not in owned and ("c", k) in dist
            ]
            if not ends:
                break
            node = ("c", min(ends)[1])
            chain = []
            while node in prev:
                parent = prev[node]
                if parent[0] == "g":
                    chain.append((parent[1], node[1]))
                node = parent
            for g, k in chain:
                match[g] = k
                owned[k] = g
        for g, k in match.items():
            c = lookup[g, k]
            result[g] = (
                c,
                dict(
                    bridge_method="external_contig_bridge",
                    support_reads=0,
                    confidence_tier="assembly_dual_anchor",
                    source=summary(c),
                    alternative_candidates=[
                        summary(v)
                        for v in sorted(found[g], key=lambda v: v["id"])
                        if v is not c
                    ],
                    competing_gaps=sorted(by_id[c["id"]] - {g}),
                    selection_reason="maximum cardinality, aggregate dual-anchor identity/bp/MAPQ, source called fraction, stable gap and contig ID",
                ),
            )
    return result


def windows(left, right, edge):
    n = edge + 50000
    return next(fasta(left))[1][-n:], next(fasta(right))[1][:n]


def plan_winner(plan, wings, edge, budget):
    if plan.get("schema") != "degap-external-bridge-plan-v2":
        raise ValueError("Bridge plan policy changed; generate a new plan")
    if plan["wings"] != list(map(sha, wings)):
        raise ValueError("Bridge plan flank mismatch")
    if not plan["winner"]:
        return None
    c, evidence = plan["winner"]
    source = evidence["source"]
    with open(plan["pool"], "rb") as f:
        f.seek(source["record_offset"])
        header = f.readline()
        if (
            not header.startswith(b">")
            or header[1:].split()[0].decode() != source["id"]
        ):
            raise ValueError("Changed bridge donor")
        seq = b"".join(line.strip() for line in _record_lines(f)).decode().upper()
    oriented = seq if source["strand"] == "+" else rc(seq)
    cuts = []
    for side, anchor, wing in zip("LR", source["anchors"], wings):
        qs, qe = anchor["query"]
        ts, te = anchor["target"]
        a = qs if source["strand"] == "+" else len(seq) - qe
        t = ts
        q = a
        for n, op in re.findall(r"(\d+)([=XID])", anchor["cigar"]):
            n = int(n)
            if op == "=" and oriented[q : q + n] != wing[t : t + n]:
                raise ValueError("Source no longer reproduces CIGAR match")
            if op == "X" and any(
                x == y for x, y in zip(oriented[q : q + n], wing[t : t + n])
            ):
                raise ValueError("Invalid bridge mismatch")
            if op != "D":
                q += n
            if op != "I":
                t += n
        fields = [
            source["id"],
            len(seq),
            qs,
            qe,
            source["strand"],
            side,
            len(wing),
            ts,
            te,
            0,
            0,
            anchor["mapq"],
            "cg:Z:" + anchor["cigar"],
        ]
        checked = project(fields, seq, wing, side, edge, "external")
        if checked != anchor:
            raise ValueError("Unverified bridge anchor")
        cuts.append(checked["cut"])
    a, b = cuts
    source_interval = sorted(
        (a, b) if source["strand"] == "+" else (len(seq) - a, len(seq) - b)
    )
    if source_interval != [source["start"], source["end"]]:
        raise ValueError("Invalid original donor coordinates")
    text = oriented[min(a, b) : max(a, b)]
    expected_right_trim = c.get("right_trim")
    if b < a and expected_right_trim is not None:
        checked_trim = _project_donor_to_right_wing(a, source["anchors"][1], len(seq))
        l_pos = _project_donor_to_left_wing(b, source["anchors"][0], len(seq))
        l_ov = (len(wings[0]) - l_pos) if l_pos is not None else None
        if (
            checked_trim != expected_right_trim
            or l_ov != c.get("left_overlap")
            or l_ov is None
            or not (500 <= checked_trim <= len(wings[1]))
            or not (500 <= l_ov <= len(wings[0]))
            or not verified_original_overlap(wings[0], wings[1], checked_trim, l_ov)
        ):
            raise ValueError("Unverified negative-gap bridge overlap")
    if (
        not re.fullmatch("[ACGT]+", text)
        or c["seq"] != text
        or source["sha256"] != sha(text)
        or b - a != c["length"]
        or budget is not None
        and b - a > budget
        or summary(c) != source
    ):
        raise ValueError("Unverified bridge interval")
    display_ids = _load_external_display_ids(plan.get("pool"))
    if display_ids:
        src_label = display_ids.get(source.get("id"))
        if src_label and "display_id" not in source:
            source = dict(source, display_id=src_label)
            evidence = dict(evidence, source=source)
        alts = evidence.get("alternative_candidates")
        if isinstance(alts, list) and any(
            isinstance(a, dict) and "display_id" not in a and a.get("id") in display_ids
            for a in alts
        ):
            evidence = dict(
                evidence,
                alternative_candidates=[
                    (
                        dict(a, display_id=display_ids[a["id"]])
                        if isinstance(a, dict) and "display_id" not in a and a.get("id") in display_ids
                        else a
                    )
                    for a in alts
                ],
            )
    return c, evidence


def _record_lines(stream):
    for line in stream:
        if line.startswith(b">"):
            break
        yield line


def _weighted_library_threads(pools, total_threads):
    """Partition total_threads across libraries proportionally to file size, summing to total_threads."""
    n = len(pools)
    if n <= 1 or total_threads <= n:
        shares = _split_threads(total_threads, n)
        if n == 2 and pools[0][0] == "hifi" and pools[1][0] == "ont":
            shares = sorted(shares)
        return shares
    try:
        sizes = [max(1, _stat_file_bytes(p)) for _, p in pools]
    except OSError:
        shares = _split_threads(total_threads, n)
        if n == 2 and pools[0][0] == "hifi" and pools[1][0] == "ont":
            shares = sorted(shares)
        return shares
    if max(sizes) * 10 <= min(sizes) * 11:
        shares = _split_threads(total_threads, n)
        if n == 2 and pools[0][0] == "hifi" and pools[1][0] == "ont":
            shares = sorted(shares)
        return shares
    total_sz = sum(sizes)
    floor_each = max(1, total_threads // (n * 2))
    shares = [max(floor_each, int(round(total_threads * (sz / total_sz)))) for sz in sizes]
    while sum(shares) > total_threads:
        idx = max(range(n), key=lambda i: (shares[i], -i))
        if shares[idx] <= 1:
            break
        shares[idx] -= 1
    while sum(shares) < total_threads:
        idx = max(range(n), key=lambda i: (sizes[i] / max(1, shares[i]), i))
        shares[idx] += 1
    return shares


class _DynamicThreadPool:
    """Distribute only *retired* library shares, never resize a running wave.

    A live library's budget can only increase. Thus even concurrent waves
    using snapshots taken at different times fit the original partition:
    each snapshot is at most its library's current share. No wave has to
    wait for another library or hold a lock during RAM/scratch admission.
    """

    def __init__(self, shares):
        self._shares = dict(enumerate(shares))
        self._lock = threading.Lock()

    def current_budget(self, idx):
        with self._lock:
            return self._shares[idx]

    def done(self, idx):
        with self._lock:
            released = self._shares.pop(idx)
            if self._shares:
                extra, remainder = divmod(released, len(self._shares))
                for rank, active in enumerate(self._shares):
                    self._shares[active] += extra + (rank < remainder)


def scan_libraries(
    pools,
    wings,
    edge,
    budget,
    threads,
    work,
    *,
    baseline=None,
    alternatives=None,
    parallel=True,
    _polish_candidates=None,
    _allow_edge=True,
):
    """Scan ordered read libraries (e.g., HiFi and ONT), concurrently when budget allows.

    Each library scans into private found/alternatives dicts, cancels siblings immediately on error,
    and replays cross-library repeat-tail proof filtering and merging in exact `pools` order.
    """
    found = defaultdict(list)
    if not pools or not wings:
        return found
    total_threads = max(1, int(threads))
    defer_filter = bool(baseline)
    can_defer = _accepts_kwarg(scan, "_defer_repeat_tail_filter")
    can_cancel = _accepts_kwarg(scan, "_cancel")
    can_polish = _polish_candidates is not None and _accepts_kwarg(scan, "_polish_candidates")
    can_rescue = _accepts_kwarg(scan, "_edge_pending")
    edge_pending = [{} for _ in pools]

    def finish():
        # Deferred edge rescue and subsequent polishing run after the join,
        # so they already have the full budget, not a per-library share.
        if not _allow_edge:
            return found
        libraries = [(p, batch) for (p, _), batch in zip(pools, edge_pending) if batch]
        return _rescue_edges(found, libraries, wings, edge, budget, total_threads, work, parallel)

    if len(pools) <= 1 or not parallel or total_threads < len(pools) or (defer_filter and not can_defer):
        for idx, (platform, pool) in enumerate(pools):
            kwargs = {"baseline": baseline, "alternatives": alternatives}
            if not parallel:
                kwargs["parallel"] = False
            if can_rescue:
                kwargs["_edge_pending"] = edge_pending[idx]
            if can_polish:
                lib_pol = _PolishPool()
                kwargs["_polish_candidates"] = lib_pol
            res = scan(pool, wings, platform, edge, budget, total_threads, work, **kwargs)
            if can_polish and lib_pol:
                _polish_candidates.setdefault(platform, _PolishPool()).merge(lib_pol)
            for g, rows in res.items():
                found[g].extend(rows)
        return finish()

    # Estimate combined worst-case scratch working set (wings + screen PAF + dual.fa + Pass-2 PAFs)
    # across all libraries sharing `work`. If free space cannot fit all libraries simultaneously,
    # run them sequentially (each releasing all its temporary files before the next starts) so
    # concurrent dual.fa + Pass-2 working sets can never trigger ENOSPC when each library fits alone.
    try:
        combined_peak = sum(
            _estimate_library_peak_scratch_bytes(platform, pool, wings) for platform, pool in pools
        )
        avail_for_libs = _available_scratch_bytes(work) - _SCRATCH_BUDGET.reserved_bytes(work)
        fits_concurrent_scratch = avail_for_libs >= combined_peak
    except OSError:
        fits_concurrent_scratch = True

    if not fits_concurrent_scratch:
        for idx, (platform, pool) in enumerate(pools):
            kwargs = {"baseline": baseline, "alternatives": alternatives}
            if can_rescue:
                kwargs["_edge_pending"] = edge_pending[idx]
            if can_polish:
                lib_pol = _PolishPool()
                kwargs["_polish_candidates"] = lib_pol
            res = scan(
                pool,
                wings,
                platform,
                edge,
                budget,
                total_threads,
                work,
                **kwargs,
            )
            if can_polish and lib_pol:
                _polish_candidates.setdefault(platform, _PolishPool()).merge(lib_pol)
            for g, rows in res.items():
                found[g].extend(rows)
        return finish()

    shares = _weighted_library_threads(pools, total_threads)
    thread_pool = _DynamicThreadPool(shares)
    can_reclaim = _accepts_kwarg(scan, "_thread_pool")
    per_lib_results = [None] * len(pools)
    per_lib_alts = [({} if alternatives is not None else None) for _ in pools]
    per_lib_polish = [(_PolishPool() if can_polish else None) for _ in pools]
    lib_cancel = _CancelToken()

    def run_one(idx):
        try:
            if lib_cancel.is_set():
                raise _CancelledError("Library scan cancelled before start")
            platform, pool = pools[idx]
            kwargs = {"baseline": baseline, "alternatives": per_lib_alts[idx]}
            if can_rescue:
                kwargs["_edge_pending"] = edge_pending[idx]
            if defer_filter:
                kwargs["_defer_repeat_tail_filter"] = True
            if can_cancel:
                kwargs["_cancel"] = lib_cancel
            if can_polish:
                kwargs["_polish_candidates"] = per_lib_polish[idx]
            if can_reclaim:
                kwargs["_thread_pool"] = lambda: thread_pool.current_budget(idx)
            return scan(pool, wings, platform, edge, budget, shares[idx], work, **kwargs)
        except _CancelledError:
            raise
        except BaseException:
            # Queued workers observe cancellation before scanning and still
            # run their finally block, unlike futures cancelled before start.
            lib_cancel.cancel()
            raise
        finally:
            thread_pool.done(idx)

    with ThreadPoolExecutor(max_workers=len(pools)) as executor:
        fut_to_idx = {executor.submit(run_one, i): i for i in range(len(pools))}
        first_err = None
        for fut in as_completed(fut_to_idx):
            idx = fut_to_idx[fut]
            try:
                per_lib_results[idx] = fut.result()
            except _CancelledError:
                continue
            except BaseException as exc:
                if first_err is None:
                    first_err = exc
        if first_err is not None:
            raise first_err

    # Deterministic library-order reduction: accumulate alternatives then apply the
    # baseline repeat-tail filter for each library with the exact same accumulated
    # proof set it would have observed in serial execution.
    acc_alts = None if alternatives is None else alternatives
    for i in range(len(pools)):
        platform, _pool = pools[i]
        res = per_lib_results[i] or {}
        if can_polish and per_lib_polish[i]:
            _polish_candidates.setdefault(platform, _PolishPool()).merge(per_lib_polish[i])
        if acc_alts is not None and per_lib_alts[i]:
            for g, plans in per_lib_alts[i].items():
                acc_alts.setdefault(g, []).extend(plans)
        if defer_filter:
            _filter_repeat_tail_rows(res, acc_alts)
        for g, rows in res.items():
            found[g].extend(rows)
    return finish()


def batch_plan(jobs, pool, edge, budget, threads, directory, *, baseline=None, parallel=True):
    from ExtensionFamilies import atomic_json, read_json

    wings = {}
    job_islands = {}
    locus_lookups = []
    for j in jobs:
        left_p = Path(j["job_dir"]) / "seqleft.fasta"
        right_p = Path(j["job_dir"]) / "seqright.fasta"
        if not (left_p.is_file() and right_p.is_file()):
            continue
        g = j["job_name"]
        wings[g] = windows(left_p, right_p, edge)
        raw_islands = (j.get("gap_info") or {}).get("internal_islands") or []
        island_seqs = [
            isl["seq"] for isl in raw_islands
            if isinstance(isl, dict) and isinstance(isl.get("seq"), str) and isl["seq"]
        ]
        if island_seqs:
            job_islands[g] = island_seqs
        elif baseline:
            locus_p = Path(j["job_dir"]) / "bridge-locus.json"
            if locus_p.is_file():
                locus = read_json(locus_p)
                span0 = locus.get("gap_span0")
                if locus.get("internal_islands") and locus.get("chromosome") and span0 and len(span0) == 2:
                    s0, e0 = int(span0[0]), int(span0[1])
                    if 0 <= s0 < e0:
                        locus_lookups.append((g, locus["chromosome"], s0, e0))
    if locus_lookups:
        fetched = fetch_fasta_intervals(baseline, [(c, s0, e0) for _, c, s0, e0 in locus_lookups])
        for g, chrom, s0, e0 in locus_lookups:
            region = fetched.get((chrom, s0, e0))
            if region:
                seqs = [m.group(0) for m in re.finditer(r"[^N]+", region)]
                if seqs:
                    job_islands[g] = seqs
    alternatives={}
    scan_kwargs = {"baseline": baseline, "alternatives": alternatives}
    if not parallel:
        scan_kwargs["parallel"] = False
    found = (
        scan(pool, wings, "external", edge, budget, threads, directory, **scan_kwargs) if wings else {}
    )
    if found and job_islands:
        for g, island_seqs in job_islands.items():
            if g not in found:
                continue
            kept = [
                c for c in found[g]
                if c.get("length", 0) > 0 and islands_uniquely_retained_in_order(c.get("seq", ""), island_seqs)
            ]
            if kept:
                found[g] = kept
            else:
                del found[g]
    winners = external_winners(found)
    for j in jobs:
        g = j["job_name"]
        if g not in wings:
            continue
        atomic_json(
            Path(j["job_dir"]) / "bridge-input.json",
            dict(
                schema="degap-external-bridge-plan-v2", pool=str(Path(pool).resolve()),
                wings=list(map(sha, wings[g])),
                winner=winners.get(g), tandem_alternatives=alternatives.get(g,[]),
            ),
        )
    return set(winners)


def _edge_single(row):
    anchors = row["anchors"]
    if len(anchors) != 2:
        return False
    if row["platform"] == "hifi":
        if not all(a.get("identity", 0) >= 0.985 for a in anchors):
            return False
        shortest = min(a["bp"] for a in anchors)
        return shortest >= 5000 or (
            shortest >= 4000 and sum(a["bp"] for a in anchors) >= 10000
            and all(a.get("clip", 999) <= 200 for a in anchors)
        )
    return row["platform"] == "ont" and all(
        a["bp"] >= 7000 and a.get("identity", 0) >= 0.99 and a.get("clip", 999) <= 50
        for a in anchors
    )


def _choose_reads_pool(rows, *, rescue):
    min_bp, fraction = (50, 0.02) if rescue else (5, 0.05)
    clusters = []
    for c in sorted(rows, key=lambda c: (c["length"], c["platform"], c["id"])):
        if (
            not clusters
            or c["length"] - clusters[-1][0]["length"]
            > max(min_bp, abs(clusters[-1][0]["length"]) * fraction)
            or (c["length"] > 0) != (clusters[-1][0]["length"] > 0)
        ):
            clusters.append([])
        clusters[-1].append(c)

    def priority(group):
        scores = list(zip(*(rank(c) for c in group)))
        # Prefer genuine negative-gap overlap deduplication over single-read ectopic insertion;
        # otherwise prefer HiFi support, cluster size, mean identity, bp, and MAPQ.
        is_overlap = all(c["length"] < 0 for c in group)
        return (
            not is_overlap and not any(c["platform"] == "hifi" for c in group),
            -len(group),
            not is_overlap,
            *[-sum(s) / len(s) for s in scores],
            tuple(sorted((c["platform"], c["id"]) for c in group)),
        )

    def _anchor_strong(a):
        if a["mapq"] < 30:
            return False
        if a["bp"] >= 3000:
            return True
        wlen = a.get("wing_len")
        return bool(
            wlen
            and 1000 <= wlen <= 3500
            and a["bp"] >= min(2200, max(500, int(0.75 * wlen)))
            and a.get("identity", 0) >= 0.95
            and a.get("clip", 999) <= 100
        )

    def strong_pair(anchors):
        if len(anchors) != 2:
            return False
        if all(_anchor_strong(a) for a in anchors):
            return True
        # Only a long, tightly projected opposite anchor can borrow uniqueness.
        left, right = anchors
        return any(
            unique["mapq"] >= 50 and unique["bp"] >= 5000 and unique.get("identity", 0) >= 0.95
            and other["mapq"] >= 20 and other["bp"] >= 10000
            and other.get("identity", 0) >= 0.97 and other.get("clip", 999) <= 50
            for unique, other in ((left, right), (right, left))
        )

    if rescue:
        peak = max(map(len, clusters), default=0)
        eligible = [g for g in clusters if len(g) == peak]
        if len(eligible) != 1 or (peak == 1 and not _edge_single(eligible[0][0])):
            return None
    else:
        eligible = [g for g in clusters if len(g) > 1 or strong_pair(g[0]["anchors"])]
    if not eligible:
        return None
    best = min(eligible, key=priority)
    median = sorted(c["length"] for c in best)[(len(best) - 1) // 2]
    seed = min(
        best,
        key=lambda c: (abs(c["length"] - median), tuple(-n for n in rank(c)), c["id"]),
    )
    return (
        seed,
        best,
        [
            dict(lengths=[c["length"] for c in g], molecules=[c["id"] for c in g],
                 **({"molecule_ids": [c["molecule_id"] for c in g]} if "molecule_id" in g[0] else {}))
            for g in clusters
            if g is not best
        ],
    )


def _has_usable_ordinary(rows):
    """True when ordinary (non-rescue) rows already yield a choosable candidate."""
    ordinary = [r for r in rows if r.get("anchor_mode") != EDGE_RESCUE]
    if not ordinary:
        return False
    if any("length" not in r or "anchors" not in r or "platform" not in r for r in ordinary):
        return True
    return _choose_reads_pool(ordinary, rescue=False) is not None


def choose_reads(rows):
    """Complete-link bands; ordinary reads have strict precedence, rescue only if ordinary yields none."""
    ordinary = [r for r in rows if r.get("anchor_mode") != EDGE_RESCUE]
    rescue_rows = [r for r in rows if r.get("anchor_mode") == EDGE_RESCUE]
    if ordinary:
        choice = _choose_reads_pool(ordinary, rescue=False)
        if choice is not None:
            return choice
    if rescue_rows:
        return _choose_reads_pool(rescue_rows, rescue=True)
    return None


def _paf_cigar_identity(fields):
    """Exact base-level identity eq / (eq + X + I + D) from an --eqx PAF record."""
    cigar = next((x[5:] for x in fields[12:] if x.startswith("cg:Z:")), "")
    if not cigar:
        alen = int(fields[10])
        return (int(fields[9]) / alen) if alen > 0 else 0.0
    eq = total = 0
    for n_str, op in re.findall(r"(\d+)([=XID])", cigar):
        n = int(n_str)
        total += n
        if op == "=":
            eq += n
    return (eq / total) if total > 0 else 0.0


def _polish_read_passes_identity(fields, read_platform, seed_platform, is_external):
    """Reject divergent paralogous reads before multi-read consensus polishing."""
    ident = _paf_cigar_identity(fields)
    if not is_external:
        # Flank-anchored full-spanning reads already passed strict bilateral anchor checks.
        return ident >= (0.95 if read_platform == "hifi" else 0.80)
    if read_platform == "hifi":
        return ident >= 0.98
    return ident >= (0.92 if seed_platform == "hifi" else 0.88)


def _polished_passes_guard(candidate, seed_seq, seed_platform):
    """Prevent consensus polishing from drifting away from a trusted spanning seed."""
    if not re.fullmatch("[ACGT]+", candidate):
        return False
    lo, hi = (0.90, 1.10) if seed_platform == "hifi" else (0.85, 1.15)
    if not (lo * len(seed_seq) <= len(candidate) <= hi * len(seed_seq)):
        return False
    return (
        _short_clip_similarity(candidate[:64], seed_seq[:64]) >= 0.80
        and _short_clip_similarity(candidate[-64:], seed_seq[-64:]) >= 0.80
    )


def polish(seed, group, local, threads, work, rejected=()):
    """Polish the isolated insertion only. Independent fragments must map uniquely.

    When >=3 flank-anchored full-spanning HiFi molecules already support the winning
    cluster, polish exclusively with those flank-verified reads so unanchored paralogous
    library reads cannot dilute low-depth subtelomeric/repeat loci. When external local
    reads are needed (1-2 spanning reads or ONT bridges), enforce platform-appropriate
    base-level identity thresholds and guard both racon and anchored_poa against drift.
    """
    from collections import Counter
    import shutil

    others = {(c["platform"], c["id"]): c["seq"] for c in group if c is not seed}
    if seed["length"] <= 0:
        return seed["seq"], "overlap_not_polished"
    seq = seed["seq"]
    seed_platform = seed.get("platform", "ont")
    participants = {c["id"] for c in group} | set(rejected)
    if others and all(s == seq for s in others.values()):
        return seq, "unanimous_full_span_consensus"
    hifi_spanning = sum(1 for c in group if c.get("platform") == "hifi")
    use_external_local = not (seed_platform == "hifi" and hifi_spanning >= 3)
    with TemporaryDirectory(dir=work) as tmp:
        d = Path(tmp)
        ref = d / "ref.fa"
        q = d / "queries.fa"
        paf = d / "reads.paf"
        ref.write_text(">bridge\n" + seq + "\n")
        query_items = [(plat, s) for (plat, _), s in others.items()]
        if use_external_local:
            query_items.extend(
                (plat, s) for (plat, k), s in local.items() if k not in participants
            )
        queries = [s for _, s in query_items]
        query_platforms = [plat for plat, _ in query_items]
        if not queries:
            return seq, "no_independent_polishing_reads"
        if _top_kmer_fraction(seq) >= REPEAT_TOP_KMER_FRAC:
            return seq, "low_complexity_not_polished"
        with q.open("w") as out:
            for i, s in enumerate(queries):
                out.write(f">m{i}\n{s}\n")
        # Pass 1: fast screen without base-level CIGAR DP to pick unique polishing reads.
        screen = d / "screen.paf"
        align_preset = "map-hifi" if all(p == "hifi" for p in query_platforms) else "map-ont"
        _run_minimap2_wave(
            [("directbridge.polish.screen", ref, q, screen, align_preset, ())],
            threads,
            parallel=False,
        )
        pre = defaultdict(list)
        for line in screen.read_text().splitlines():
            f = line.split("\t")
            i = int(f[0][1:])
            a, b = map(int, f[7:9])
            if (
                20 <= int(f[11]) < 255
                and (i >= len(others) or (b - a) >= 0.8 * len(seq))
            ):
                pre[i].append(f)
        chosen = sorted(
            (i for i, v in pre.items() if len(v) == 1),
            key=lambda i: (
                i >= len(others),
                -(int(pre[i][0][9]) / max(1, int(pre[i][0][10]))),
                -int(pre[i][0][10]),
                i,
            ),
        )[:60]
        if not chosen:
            return seq, "no_unique_polishing_alignments"
        q_sub = d / "queries_sub.fa"
        with q_sub.open("w") as out:
            for i in chosen:
                out.write(f">m{i}\n{queries[i]}\n")
        _run_minimap2_wave(
            [("directbridge.polish.align", ref, q_sub, paf, align_preset, ("-c", "--eqx"))],
            threads,
            parallel=False,
        )
        aligned = defaultdict(list)
        for line in paf.read_text().splitlines():
            f = line.split("\t")
            i = int(f[0][1:])
            a, b = map(int, f[7:9])
            is_ext = i >= len(others)
            if (
                20 <= int(f[11]) < 255
                and (is_ext or (b - a) >= 0.8 * len(seq))
                and _polish_read_passes_identity(f, query_platforms[i], seed_platform, is_ext)
            ):
                aligned[i].append(f)
        hits = [(i, v[0]) for i, v in aligned.items() if len(v) == 1]
        if not hits:
            return seq, "no_unique_polishing_alignments"
        mapper = shutil.which("racon")
        if mapper:
            paf.write_text("".join("\t".join(f) + "\n" for _, f in hits))
            out = d / "consensus.fa"
            with out.open("w") as stream:
                res = subprocess.run(
                    [mapper, "-t", str(threads), str(q_sub), str(paf), str(ref)],
                    stdout=stream,
                )
            polished = list(fasta(out)) if res.returncode == 0 else []
            if len(polished) == 1 and _polished_passes_guard(
                polished[0][1], seq, seed_platform
            ):
                return polished[0][1], "racon"
        # A target-anchored partial order graph. An insertion is ONE allele
        # node regardless of its length, and deletions are edges. Choose only
        # paths actually connected by observations; clipped reads never vote
        # for deletion of a draft end. Prefer the backbone for an exact tie.
        from math import log

        start = (-1, 0, "")
        end = (len(seq) + 1, 0, "")
        edges = defaultdict(Counter)
        draft = [start] + [(i, 1, b) for i, b in enumerate(seq)] + [end]
        for a, b in zip(draft, draft[1:]):
            edges[a][b] += 1
        for i, f in hits:
            s = queries[i] if f[4] == "+" else rc(queries[i])
            qi = int(f[2]) if f[4] == "+" else len(s) - int(f[3])
            ti = int(f[7])
            path = [start] if ti == 0 else []
            cigar = next(x[5:] for x in f[12:] if x.startswith("cg:Z:"))
            for n, op in re.findall(r"(\d+)([=XID])", cigar):
                n = int(n)
                if op == "I":
                    path.append((ti, 0, s[qi : qi + n]))
                    qi += n
                elif op == "D":
                    ti += n
                else:
                    path.extend((ti + j, 1, s[qi + j]) for j in range(n))
                    ti += n
                    qi += n
            if ti == len(seq):
                path.append(end)
            for a, b in zip(path, path[1:]):
                edges[a][b] += 1
        score = {start: (0.0, 0)}
        prev = {}
        for a in sorted(edges):
            if a not in score:
                continue
            total = sum(edges[a].values())
            for b, n in sorted(edges[a].items()):
                is_draft = b == end or b[1] == 1 and b[2] == seq[b[0]]
                value = (score[a][0] + log(n / total), score[a][1] + int(is_draft))
                if b not in score or value > score[b]:
                    score[b] = value
                    prev[b] = a
        path = []
        node = end
        while node != start:
            path.append(node[2])
            node = prev[node]
        text = "".join(reversed(path))
        if _polished_passes_guard(text, seq, seed_platform):
            return text, "anchored_poa"
        return (
            (seq, "consensus_drift_rejected")
            if re.fullmatch("[ACGT]+", text)
            else (seq, "invalid_consensus")
        )


def _resolve_read_ids_map(prepared, platform):
    """Locate read_ids.tsv.gz for a prepared or read-subtracted platform FASTA."""
    import json

    resolved_parent = (prepared / (platform + "_reads.fa")).resolve().parent
    current = resolved_parent
    seen = set()
    for _ in range(4):
        mapping = current / "read_ids.tsv.gz"
        if mapping.is_file():
            return mapping
        seen.add(current)
        receipt_path = current / "read-subtraction.json"
        if not receipt_path.is_file():
            break
        parent_fasta = (
            json.loads(receipt_path.read_text()).get("parent_fasta") or {}
        ).get("path")
        if not parent_fasta:
            break
        next_dir = Path(parent_fasta).resolve().parent
        if next_dir in seen:
            break
        current = next_dir
    return resolved_parent / "read_ids.tsv.gz"


def normalized_read_maps(base):
    """Prepared-ID bindings shared by bridge votes and seam witnesses."""
    if not getattr(base, "out", None):
        return {}
    prepared = Path(base.out) / "processed_reads"
    receipt = prepared / "manifest.json"
    prefixes = json.loads(receipt.read_text()).get("normalized_ids", {}) if receipt.exists() else {}
    return {p: (prefixes[p], _resolve_read_ids_map(prepared, p))
            for p in ("hifi", "ont") if prefixes.get(p)}


def original_read_ids(keys, maps, *, strict=True):
    """Resolve only requested (platform, converted ID) pairs; raw IDs need no map."""
    import csv
    import gzip

    ids = {}
    for platform, (_, mapping) in maps.items():
        wanted = {name for p, name in keys if p == platform}
        if not wanted:
            continue
        with gzip.open(mapping, "rt") as stream:
            for entry in csv.DictReader(stream, delimiter="\t"):
                key = entry["converted_id"]
                if key in wanted:
                    ids[platform, key] = entry["original_id"].split()[0]
                    wanted.remove(key)
                    if not wanted:
                        break
        if strict and wanted:
            raise ValueError("Selected bridge reads absent from original ID map")
    return ids


def original_molecules(rows, base):
    """Resolve selected normalized IDs only; two captures of a molecule are one vote."""
    ids = original_read_ids([(r["platform"], r["id"]) for r in rows], normalized_read_maps(base))
    # Deduplicate separately so ordinary and rescue captures never shadow one another.
    unique = {}
    for row in sorted(
        rows,
        key=lambda c: (c["platform"] != "hifi", tuple(-n for n in rank(c)), c["id"]),
    ):
        molecule = ids.get((row["platform"], row["id"]), row["id"])
        row["molecule_id"] = molecule
        unique.setdefault((row.get("anchor_mode") == EDGE_RESCUE, molecule), row)
    return list(unique.values())


def _platform_from_filename(name, default_platform):
    if name.startswith("hifi."):
        return "hifi"
    if name.startswith("ont."):
        return "ont"
    return default_platform if default_platform in ("hifi", "ont") else "ont"


def _seek_record(pool_path, offset, expected_id, expected_sha=None):
    with open(pool_path, "rb") as f:
        f.seek(offset)
        header = f.readline()
        if not header.startswith(b">") or header[1:].split()[0].decode() != expected_id:
            raise ValueError("Changed read-bridge donor: " + expected_id)
        seq = b"".join(line.strip() for line in _record_lines(f)).decode().upper()
    if expected_sha and sha(seq) != expected_sha:
        raise ValueError("Changed read-bridge molecule sequence: " + expected_id)
    return seq


def _is_verified_read_subtracted_pool(path):
    """True when `path` resides alongside a read-subtraction.json receipt."""
    try:
        return (Path(path).resolve().parent / "read-subtraction.json").is_file()
    except OSError:
        return False


def _draft_coverage_status(
    draft_len,
    intervals,
    *,
    min_depth=3,
    min_covered_frac=0.90,
    max_uncovered_span=1000,
):
    """Return (coverage_complete, low_depth_intervals) over [0, draft_len] via sweep-line."""
    if draft_len <= 0:
        return True, []
    events = []
    for ts, te in intervals:
        lo = max(0, min(draft_len, int(ts)))
        hi = max(0, min(draft_len, int(te)))
        if hi > lo:
            events.append((lo, 1))
            events.append((hi, -1))
    if not events:
        return False, [(0, draft_len)]
    events.sort()
    depth = 0
    prev = 0
    bases_ge_min = 0
    max_zero_span = 0
    cur_zero_len = 0
    low_intervals = []

    def _consume(start, end, d):
        nonlocal bases_ge_min, max_zero_span, cur_zero_len
        seg = end - start
        if seg <= 0:
            return
        if d >= min_depth:
            bases_ge_min += seg
        else:
            if low_intervals and low_intervals[-1][1] == start:
                low_intervals[-1] = (low_intervals[-1][0], end)
            else:
                low_intervals.append((start, end))
        if d == 0:
            cur_zero_len += seg
            if cur_zero_len > max_zero_span:
                max_zero_span = cur_zero_len
        else:
            cur_zero_len = 0

    i = 0
    n = len(events)
    while i < n:
        pos = events[i][0]
        if pos > prev:
            _consume(prev, pos, depth)
        while i < n and events[i][0] == pos:
            depth += events[i][1]
            i += 1
        prev = pos
    if prev < draft_len:
        _consume(prev, draft_len, depth)

    complete = (
        max_zero_span <= max_uncovered_span
        and bases_ge_min * 100 >= draft_len * int(round(min_covered_frac * 100))
    )
    return complete, low_intervals


def _intervals_overlap_bp(read_ivls, target_ivls):
    """Return total overlapping bp between read_ivls and sorted disjoint target_ivls."""
    if not read_ivls or not target_ivls:
        return 0
    merged = []
    for s, e in sorted(read_ivls):
        if e <= s:
            continue
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    total = 0
    i = j = 0
    while i < len(merged) and j < len(target_ivls):
        rs, re_ = merged[i]
        ts, te = target_ivls[j]
        ov = min(re_, te) - max(rs, ts)
        if ov > 0:
            total += ov
        if re_ <= te:
            i += 1
        else:
            j += 1
    return total


def _select_polish_hits_from_paf(
    paf,
    names,
    exclude_ids_by_gap,
    allowed_gaps,
    already_ids_by_gap,
    existing_counts,
    *,
    low_cov_by_gap=None,
):
    """Parse one polish-recruitment PAF and choose up to remaining slots (<=60) per allowed gap."""
    by_read = defaultdict(list)
    with paf.open() as stream:
        for line in stream:
            f = line.rstrip().split("\t")
            mq = int(f[11])
            if 20 <= mq < 255:
                g, _blen = names[f[5]]
                ts, te = int(f[7]), int(f[8])
                by_read[f[0]].append((g, int(f[10]), mq, ts, te))
    wanted_by_gap = defaultdict(list)
    read_intervals = {}
    for rid, hits in by_read.items():
        gaps_hit = {h[0] for h in hits}
        if len(gaps_hit) == 1:
            g, span, mq, _ts, _te = max(hits, key=lambda x: (x[1], x[2]))
            if g not in allowed_gaps:
                continue
            if rid in exclude_ids_by_gap.get(g, set()) or rid in already_ids_by_gap.get(g, set()):
                continue
            ivls = [(h[3], h[4]) for h in hits if h[4] > h[3]]
            read_intervals[(g, rid)] = ivls
            low_ivls = (low_cov_by_gap or {}).get(g)
            uncov_bp = _intervals_overlap_bp(ivls, low_ivls) if low_ivls else 0
            wanted_by_gap[g].append((1 if uncov_bp > 0 else 0, uncov_bp, span, mq, rid))
    wanted_ids = set()
    chosen_per_gap = {}
    chosen_intervals_by_gap = {}
    for g, items in wanted_by_gap.items():
        cur_n = existing_counts.get(g, 0)
        free_slots = max(0, 60 - cur_n)
        low_ivls = (low_cov_by_gap or {}).get(g)
        if low_ivls and free_slots < 30:
            replace_cap = min(30 - free_slots, max(0, cur_n - 30))
        else:
            replace_cap = 0
        if free_slots <= 0 and replace_cap <= 0:
            continue
        top = []
        used_replace = 0
        for has_uncov, _uncov_bp, _span, _mq, rid in sorted(items, reverse=True):
            if len(top) < free_slots:
                top.append(rid)
            elif has_uncov and used_replace < replace_cap:
                top.append(rid)
                used_replace += 1
            else:
                break
        if top:
            chosen_per_gap[g] = set(top)
            chosen_intervals_by_gap[g] = {rid: read_intervals[(g, rid)] for rid in top}
            wanted_ids.update(top)
    return wanted_ids, chosen_per_gap, chosen_intervals_by_gap


def _recruit_polishing_pointers(
    pools,
    drafts,
    exclude_ids_by_gap,
    threads,
    work,
    *,
    parallel=True,
    candidate_pools=None,
    working_pools=None,
):
    """Recruit up to 60 unique MAPQ>=20 polishing read pointers per gap.

    Fast two-stage recruitment:
    1) Candidate-first: map the already-extracted compact Pass-1 candidate records against
       drafts.fa (active loci only, reusing known byte offsets directly).
    2) Residual fallback: for gaps still below MIN_POLISH_RECRUIT_READS (30) OR with incomplete
       draft coverage (<90% bases at depth >=3 or any uncovered span >1000 bp), map the
       active residual pool (`working_pools` when provided, else `pools`) and extract only
       the chosen offsets via O(1) .fai seek / fast binary scanner. Never re-scans an
       unsubtracted 200+ GB parent FASTA when `working_pools` is a verified read-subtracted
       residual pool.
    """
    result = defaultdict(list)
    result_intervals = defaultdict(list)  # gap -> list[list[(ts, te)]] aligned with result[g]
    active = {g: seq for g, seq in drafts.items() if seq and _top_kmer_fraction(seq) < REPEAT_TOP_KMER_FRAC}
    if not active or not pools:
        return result
    from_working = working_pools is not None and working_pools != pools
    recruited_ids = defaultdict(set)  # gap -> set of (platform, rid)

    with TemporaryDirectory(dir=work) as tmp:
        tmp_dir = Path(tmp)
        ref = tmp_dir / "drafts.fa"
        names = {}
        with ref.open("w") as out:
            for i, (g, seq) in enumerate(sorted(active.items())):
                key = f"b{i}"
                names[key] = (g, len(seq))
                out.write(f">{key}\n{seq}\n")

        # Stage 1: Fast candidate-first recruitment using Pass-1 extracted records in RAM.
        if candidate_pools:
            ordered_platforms = [p for p, _ in (working_pools if working_pools is not None else pools)]
            cand_jobs = []
            cand_entries = []
            for idx, platform in enumerate(ordered_platforms):
                records = _polish_records(candidate_pools.get(platform, {}), active, exclude_ids_by_gap)
                if not records:
                    continue
                cand_fa = tmp_dir / f"polish_cand_{idx}_{platform}.fa"
                with cand_fa.open("w") as out:
                    for rid, (seq, _off) in records.items():
                        out.write(f">{rid}\n{seq}\n")
                paf = tmp_dir / f"polish_cand_{idx}_{platform}.paf"
                preset = "map-hifi" if platform == "hifi" else "map-ont"
                cand_entries.append((platform, records, paf))
                cand_jobs.append(
                    (
                        f"directbridge.polish_cand.{platform}",
                        ref,
                        cand_fa,
                        paf,
                        preset,
                        ("--secondary=no",),
                    )
                )
            if cand_jobs:
                _run_minimap2_wave(cand_jobs, threads, parallel=parallel)
                for platform, records, paf in cand_entries:
                    already_plat = {
                        g: {r for p0, r in rset if p0 == platform}
                        for g, rset in recruited_ids.items()
                    }
                    existing_counts = {g: len(rows) for g, rows in result.items()}
                    wanted_ids, chosen_per_gap, chosen_ivls = _select_polish_hits_from_paf(
                        paf,
                        names,
                        exclude_ids_by_gap,
                        active,
                        already_plat,
                        existing_counts,
                    )
                    if not wanted_ids:
                        continue
                    for g, rset in chosen_per_gap.items():
                        g_ivls = chosen_ivls.get(g, {})
                        for rid in sorted(rset):
                            if rid in records and len(result[g]) < 60:
                                seq, off = records[rid]
                                entry = dict(
                                    platform=platform,
                                    id=rid,
                                    record_offset=off,
                                    sha256=sha(seq),
                                )
                                if from_working:
                                    entry["pool"] = "working"
                                result[g].append(entry)
                                result_intervals[g].append(g_ivls.get(rid, []))
                                recruited_ids[g].add((platform, rid))

        # Stage 2: Fallback for gaps below MIN_POLISH_RECRUIT_READS OR with incomplete draft coverage.
        min_needed = max(0, int(MIN_POLISH_RECRUIT_READS))
        cov_min_depth = min(3, max(1, min_needed)) if min_needed > 0 else 0

        def residual(gaps):
            needy, low_cov = set(), {}
            for g in gaps:
                flat = [iv for ivs in result_intervals[g] for iv in ivs]
                ok, low = (_draft_coverage_status(len(active[g]), flat, min_depth=cov_min_depth)
                           if cov_min_depth else (True, []))
                if len(result[g]) < min_needed or not ok:
                    needy.add(g)
                    if low:
                        low_cov[g] = low
            return needy, low_cov

        # Prefer the read-subtracted residual working_pools (retains 100% of gap/unmapped reads)
        # instead of scanning a 200+ GB raw parent_fasta.
        stage2_pools = working_pools if working_pools is not None else pools
        stage2_from_working = from_working and stage2_pools is working_pools

        def _scan_pool_wave(scan_pools, target_gaps, tag_working, tag_prefix):
            # Give HiFi the full grant first, then re-evaluate both depth
            # and uncovered intervals before paying for a residual ONT scan.
            for idx, (platform, pool) in sorted(enumerate(scan_pools), key=lambda x: x[1][0] != "hifi"):
                target_gaps, low_cov_by_gap = residual(target_gaps)
                if not target_gaps:
                    break
                needy_ref = tmp_dir / f"{tag_prefix}_{idx}_needy.fa"
                needy_names = {key: row for key, row in names.items() if row[0] in target_gaps}
                with needy_ref.open("w") as out:
                    for key, (g, _) in needy_names.items():
                        out.write(f">{key}\n{active[g]}\n")
                preset = "map-hifi" if platform == "hifi" else "map-ont"
                paf = tmp_dir / f"{tag_prefix}_{idx}_{platform}.paf"
                job = (f"directbridge.{tag_prefix}.{platform}", needy_ref, pool, paf,
                       preset, ("--secondary=no",))
                _run_minimap2_wave([job], threads, parallel=parallel)
                already_plat = {
                    g: {r for p0, r in rset if p0 == platform}
                    for g, rset in recruited_ids.items()
                }
                existing_counts = {g: len(rows) for g, rows in result.items()}
                wanted_ids, chosen_per_gap, chosen_ivls = _select_polish_hits_from_paf(
                    paf,
                    needy_names,
                    exclude_ids_by_gap,
                    target_gaps,
                    already_plat,
                    existing_counts,
                    low_cov_by_gap=low_cov_by_gap,
                )
                if not wanted_ids:
                    continue
                extracted = _extract_fasta_records(pool, wanted_ids, check_duplicate_ids=frozenset())
                for g, rset in chosen_per_gap.items():
                    g_ivls = chosen_ivls.get(g, {})
                    new_items = []
                    for rid in sorted(rset):
                        if rid in extracted:
                            seq, off = extracted[rid]
                            entry = dict(
                                platform=platform,
                                id=rid,
                                record_offset=off,
                                sha256=sha(seq),
                            )
                            if tag_working:
                                entry["pool"] = "working"
                            new_items.append((rid, entry, g_ivls.get(rid, [])))
                    if not new_items:
                        continue
                    overflow = len(result[g]) + len(new_items) - 60
                    if overflow > 0:
                        n_cur = len(result[g])
                        keep = max(0, 60 - len(new_items))
                        if keep == 0:
                            result[g].clear()
                            result_intervals[g].clear()
                        elif keep < n_cur:
                            iv_list = result_intervals[g]
                            order = sorted(
                                range(n_cur),
                                key=lambda i: (
                                    sum(s + e for s, e in iv_list[i]) / (2 * len(iv_list[i]))
                                    if iv_list[i]
                                    else 0.0
                                ),
                            )
                            keep_set = {order[int(k * n_cur / keep)] for k in range(keep)}
                            result[g] = [result[g][i] for i in range(n_cur) if i in keep_set]
                            result_intervals[g] = [iv_list[i] for i in range(n_cur) if i in keep_set]
                        recruited_ids[g] = {(e["platform"], e["id"]) for e in result[g]}
                    for rid, entry, ivs in new_items:
                        if len(result[g]) < 60:
                            result[g].append(entry)
                            result_intervals[g].append(ivs)
                            recruited_ids[g].add((platform, rid))

        _scan_pool_wave(stage2_pools, active, stage2_from_working, "polish_recruit")

        # Only if working_pools is NOT a verified read-subtracted residual pool AND a gap still
        # has 0 polishing reads, fall back to `pools` (e.g., synthetic caller passing distinct pools).
        if stage2_from_working:
            still_empty = {g for g in active if min_needed and not result[g]}
            if still_empty and not all(_is_verified_read_subtracted_pool(p) for _, p in stage2_pools):
                _scan_pool_wave(pools, still_empty, False, "polish_parent")
    return result


def _resolve_read_pool(base, directory, platform):
    wpath = (getattr(base, "reads_info", None) or {}).get("working_" + platform)
    if wpath:
        return Path(wpath).resolve()
    return (Path(directory) / "processed_reads" / f"{platform}_reads.fa").resolve()


def _sampled_pool_sha256(path, size, mtime_ns):
    """Fast (<5 ms) head + middle + tail sampled SHA-256 fingerprint for >16 MiB pools."""
    chunk = _POOL_SAMPLE_CHUNK_BYTES
    h = hashlib.sha256()
    h.update(f"sampled-v1:{size}:{mtime_ns}:".encode("ascii"))
    with open(path, "rb") as f:
        head = f.read(chunk)
        h.update(head)
        mid = max(0, (size - chunk) // 2)
        f.seek(mid)
        h.update(f.read(chunk))
        tail = max(0, size - chunk)
        f.seek(tail)
        h.update(f.read(chunk))
    return h.hexdigest()


def _pool_binding(path, *, force_full=False):
    from FamilyTools import content_hash
    path = Path(path).resolve(strict=True)
    st = path.stat()
    use_full = (
        force_full
        or st.st_size <= _POOL_FULL_SHA_MAX_BYTES
        or os.environ.get("CGAT_STRICT_VERIFY") == "1"
    )
    if use_full:
        meta = {'size': st.st_size, 'sha256': content_hash(path)}
    else:
        meta = {
            'size': st.st_size,
            'sha256': _sampled_pool_sha256(path, st.st_size, st.st_mtime_ns),
            'binding_mode': 'sampled-v1',
            'mtime_ns': st.st_mtime_ns,
        }
    receipts = {name: content_hash(path.parent / name) for name in
                ('read-subtraction.json', 'conversion.json', 'manifest.json') if (path.parent / name).is_file()}
    if receipts:
        meta['receipt_sha256'] = receipts
    return meta


def _verify_pool(path, meta):
    force_full = isinstance(meta, dict) and meta.get('binding_mode') != 'sampled-v1'
    if _pool_binding(path, force_full=force_full) != meta:
        raise ValueError('Changed prepared read pool; regenerate bridge plan: ' + str(path))


def batch_read_plan(
    jobs,
    preproc_dir,
    edge,
    budget,
    threads,
    directory,
    *,
    skip_gaps=(),
    baseline=None,
    parallel=True,
    pools=None,
    polishing_pools=None,
):
    """Scan prepared HiFi/ONT libraries once across all gaps and seal compact per-job plans."""
    from ExtensionFamilies import atomic_json

    if not jobs:
        return
    preproc = Path(preproc_dir) / "processed_reads"
    if pools is None:
        pools = [(p, preproc / f"{p}_reads.fa") for p in ('hifi','ont') if (preproc/f"{p}_reads.fa").is_file()]
    pools = [(p, Path(path).resolve(strict=True)) for p,path in pools]
    polish = pools if polishing_pools is None else [(p, Path(path).resolve(strict=True)) for p,path in polishing_pools]
    pool_meta = {p:_pool_binding(path) for p,path in pools}
    polish_meta = {} if polish == pools else {p:dict(binding=_pool_binding(path), source=str(path)) for p,path in polish}
    if not pools:
        return
    all_wings = {}
    for j in jobs:
        left_p = Path(j["job_dir"]) / "seqleft.fasta"
        right_p = Path(j["job_dir"]) / "seqright.fasta"
        if not (left_p.is_file() and right_p.is_file()):
            continue
        all_wings[j["job_name"]] = windows(left_p, right_p, edge)
    target_wings = {g: w for g, w in all_wings.items() if g not in set(skip_gaps)}
    found = defaultdict(list)
    alternatives={}
    polish_candidates = {}
    if target_wings:
        found = scan_libraries(
            pools,
            target_wings,
            edge,
            budget,
            threads,
            directory,
            baseline=baseline,
            alternatives=alternatives,
            parallel=parallel,
            _polish_candidates=polish_candidates,
        )

    # Nominate draft bridges to recruit library-wide polishing reads in one batched pass.
    drafts = {}
    exclude_ids = defaultdict(set)
    for j in jobs:
        g = j["job_name"]
        rows = found.get(g, [])
        if not rows:
            continue
        exclude_ids[g] = {r["id"] for r in rows}
        # Rough preview choice for polishing target selection.
        choice = choose_reads([dict(r) for r in rows])
        if choice and choice[0]["length"] > 0 and choice[0].get("anchor_mode") != EDGE_RESCUE:
            drafts[g] = choice[0]["seq"]
    recruit_kwargs = {} if parallel else {"parallel": False}
    if drafts and _accepts_kwarg(_recruit_polishing_pointers, "candidate_pools"):
        if polish_candidates:
            recruit_kwargs["candidate_pools"] = polish_candidates
        if polish != pools:
            recruit_kwargs["working_pools"] = pools
    polish_ptrs = _recruit_polishing_pointers(
        polish, drafts, exclude_ids, threads, directory, **recruit_kwargs
    )
    polish_candidates.clear()
    locus_cache = _batch_locus_census(jobs, found, all_wings, dict(pools), baseline)
    for p,path in pools:
        _verify_pool(path, pool_meta[p])
    if polish_meta:
        for p, path in polish:
            _verify_pool(path, polish_meta[p]['binding'])
    for j in jobs:
        g = j["job_name"]
        if g not in all_wings:
            continue
        atomic_json(
            Path(j["job_dir"]) / "read-bridge-plan.json",
            dict(
                schema="degap-read-bridge-plan-v2", tandem_alternatives=alternatives.get(g,[]),
                wings=list(map(sha, all_wings[g])),
                pools=pool_meta,
                **({"polishing_pools":polish_meta} if polish != pools else {}),
                candidates=[summary(c) for c in found.get(g, [])],
                polishing_reads=polish_ptrs.get(g, []),
                **({"locus_census": locus_cache[g]} if g in locus_cache else {}),
            ),
        )


CONSENSUS_METHODS = {"racon", "anchored_poa", "unanimous_full_span_consensus"}
SLIPPAGE_REASON = "repeat_slippage_unresolved_length"


def _sequence_digest(seq):
    return hashlib.sha256(seq.upper().encode('ascii')).hexdigest()


def _wing_no_complex_block(wing):
    measured = False
    for start in range(0, len(wing) - 999, 1000):
        block = wing[start:start + 1000].upper()
        if re.fullmatch("[ACGT]+", block):
            measured = True
            if _top_kmer_fraction(block) < REPEAT_TOP_KMER_FRAC:
                return False
    return True if measured else None


def _severely_dispersed(n, w, k, s, lo, hi):
    return n >= 12 and 5 * w <= n and k >= 6 and 2 * s >= k and hi >= 10 * lo


def _read_decision(metrics, method):
    if metrics.get("anchor_mode") == EDGE_RESCUE:
        if metrics["severe_dispersion"] or metrics["seed_top10_5mer_fraction"] >= REPEAT_TOP_KMER_FRAC:
            return dict(decision="diagnostic_only", reason=SLIPPAGE_REASON)
        if not metrics["edge_single"] and not (metrics["edge_agreement"] and method in CONSENSUS_METHODS):
            return dict(decision="diagnostic_only", reason="gap_edge_no_consensus")
    proof = metrics["locus_proof"]
    withheld = (metrics["severe_dispersion"] and method not in CONSENSUS_METHODS
                and (method == "low_complexity_not_polished" or metrics["seed_top10_5mer_fraction"] >= 0.60)
                and (metrics["wing_no_complex_block"] == [True, True] or metrics["best_paired_mapq"] < 55)
                and (not proof or len(proof["molecules"]) < 2))
    return dict(decision="diagnostic_only" if withheld else "pass", reason=SLIPPAGE_REASON if withheld else None)


def assess_negative_overlap_conflict(seed, group, alternatives):
    """Detect conflicting positive spanning clusters contradicting a negative-overlap bridge."""
    pos_clusters = [
        a["lengths"]
        for a in (alternatives or ())
        if a.get("lengths") and a["lengths"][0] > 0
    ]
    # read_bridge already resolves captures through original_molecules().
    winner_votes = len(group)
    if not pos_clusters:
        return dict(
            decision="pass",
            reason=None,
            positive_voters=0,
            positive_clusters=0,
            winner_votes=winner_votes,
            severe_dispersion=False,
        )
    pos_voters = sum(len(c) for c in pos_clusters)
    n_pos_clusters = len(pos_clusters)
    pos_lengths = [n for c in pos_clusters for n in c]
    lo, hi = min(pos_lengths), max(pos_lengths)
    singletons = sum(len(c) == 1 for c in pos_clusters)
    max_pos = max(map(len, pos_clusters))
    severe = _severely_dispersed(pos_voters, max_pos, n_pos_clusters, singletons, lo, hi)
    # Only discount dispersion *among the outliers*, never a competing vote.
    # The two strong anchors must belong to the same molecule (255 is unknown).
    overwhelming = (
        winner_votes >= max(5, 3 * pos_voters)
        and max_pos < max(3, winner_votes // 4)
        and any(len(row.get("anchors", ())) == 2
                and all(type(a.get("mapq")) is int and 50 <= a["mapq"] < 255 for a in row["anchors"])
                for row in group)
    )
    conflicting = (
        pos_voters > winner_votes
        or (n_pos_clusters >= 2 and pos_voters >= winner_votes)
        or (winner_votes < 5 and singletons >= 3)
        or (severe and not overwhelming)
    )
    return dict(
        decision="diagnostic_only" if conflicting else "pass",
        reason="conflicting_positive_spanning_clusters" if conflicting else None,
        positive_voters=pos_voters,
        positive_clusters=n_pos_clusters,
        winner_votes=winner_votes,
        severe_dispersion=severe,
    )


def assess_read_bridge(seed, group, alternatives, wings, proposal, method, locus_proof=None):
    """Pure delivery policy over the final original-ID-deduplicated selection."""
    clusters = [[m["length"] for m in group]] + [a["lengths"] for a in alternatives if a["lengths"][0] > 0]
    lengths = [n for cluster in clusters for n in cluster]
    n, w, k, s = len(lengths), len(group), len(clusters), sum(len(c) == 1 for c in clusters)
    lo, hi = min(lengths), max(lengths)
    if lo <= 0:
        raise ValueError("Expected a positive-length read winner")
    metrics = dict(policy="read-slippage-v1", positive_voters=n, winner_votes=w, positive_clusters=k,
                   singleton_clusters=s, min_bp=lo, max_bp=hi, severe_dispersion=_severely_dispersed(n,w,k,s,lo,hi),
                   seed_top10_5mer_fraction=_top_kmer_fraction(seed["seq"].upper()),
                   wing_no_complex_block=[_wing_no_complex_block(wing) for wing in wings],
                   best_paired_mapq=max(min(a["mapq"] for a in m["anchors"]) for m in group),
                   proposal_sha256=_sequence_digest(proposal), wing_sha256=[_sequence_digest(wing) for wing in wings],
                   locus_proof=locus_proof)
    if seed.get("anchor_mode") == EDGE_RESCUE:
        votes = {m["molecule_id"] for m in group}
        spans = [m["length"] for m in group] + [len(proposal)]
        agrees = max(spans) - min(spans) <= max(50, min(spans) * 0.02)
        metrics.update(anchor_mode=EDGE_RESCUE,
                       edge_single=len(group) == 1 and not alternatives and _edge_single(seed) and agrees,
                       edge_agreement=len(votes) >= 2 and agrees)
    return dict(metrics, **_read_decision(metrics, method))


def _outer_side(anchor, wing, read, origin, strand):
    """Nominate exact words only inside clean aligned exterior cores. Positions on
    the read are in gap orientation (also for reverse-strand PAF records)."""
    from bisect import bisect_right
    from TandemTail import outer_probes

    if (anchor["bp"] < 3000 or not 50 <= anchor["mapq"] <= 254 or anchor["identity"] < .95
            or anchor["clip"] > 100 or anchor["clip_mode"] == "repeat_tail" or anchor["strand"] != strand):
        return
    start, end = anchor["target"]
    qa, qb = anchor["query"]
    if strand == "-":
        qa, qb = len(read) - qb, len(read) - qa
    if not (0 <= start < end <= len(wing) and 0 <= qa < qb <= len(read)):
        raise ValueError("Invalid locus anchor interval")
    # Map reference coordinates through the full eqx alignment, never interpolate
    # across indels or use substring search as evidence of placement.
    q, t = qa, start
    runs, starts = [], []
    ops = _CIGAR_RE.findall(anchor["cigar"])
    if ''.join(n + op for n, op in ops) != anchor["cigar"]:
        raise ValueError("Invalid locus anchor CIGAR")
    for n, op in ops:
        n = int(n)
        if n <= 0:
            raise ValueError("Invalid zero-length locus CIGAR operation")
        if op == '=' and wing[t:t + n] != read[q:q + n]:
            return
        if op != 'I':
            starts.append(t)
            runs.append((t, t + n, q, op))
            t += n
        if op != 'D':
            q += n
    if (q, t) != (qb, end):
        raise ValueError("Locus anchor CIGAR disagrees with intervals")
    aligned = sum(int(n) for n, op in ops if op in '=X')
    identity = sum(int(n) for n, op in ops if op == '=') / sum(int(n) for n, _ in ops)
    if aligned != anchor['bp'] or identity < .95 or abs(identity - anchor['identity']) > 1e-9:
        return

    def read_pos(t):
        if t == end:
            return qb
        a, _, q, op = runs[bisect_right(starts, t) - 1]
        return q if op == 'D' else q + t - a

    probes = {}
    # A repetitive inner tip does not disqualify a clean outer 3-kb core.
    for a in sorted(set(range(start, end - 2999, 3000)) | {end - 3000}):
        if a < start:
            continue
        core = wing[a:a + 3000]
        donor = read[read_pos(a):read_pos(a + 3000)]
        for i, word in outer_probes(core, donor, identity=anchor["identity"], floor=.95, mapq=anchor["mapq"]):
            t = a + i
            _, run_end, _, op = runs[bisect_right(starts, t) - 1]
            j = read_pos(t)
            if op == '=' and t + 31 <= run_end and read[j:j + 31] == word:
                probes[t] = dict(word=word, baseline_start0=origin + t, oriented_read_start0=j)
    if probes:
        # Absolute extent of the mapping window; PAF target offsets are relative to it.
        return dict(wing_interval0=[origin, origin + len(wing)], anchors_bp=anchor["bp"], mapq=anchor["mapq"],
                    identity=anchor["identity"], probes=[probes[t] for t in sorted(probes)])


def _nominate_molecule(row, raw, wings, span):
    if sha(raw) != row["molecule_sha256"]:
        # Attempt-selected reads may store the reverse complement of a prepared record.
        raw = rc(raw)
        if sha(raw) != row["molecule_sha256"]:
            raise ValueError("Locus molecule differs from its source")
    if len(raw) != row['molecule_length'] or row['strand'] not in {'+', '-'}:
        raise ValueError('Invalid locus molecule length or orientation')
    if span[0] < len(wings[0]):
        return
    read = raw if row["strand"] == '+' else rc(raw)
    a, b = row['start'], row['end']
    if row['strand'] == '-':
        a, b = len(read) - b, len(read) - a
    if (read[a:b] != row['seq'] or len(row['anchors']) != 2
            or [h['cut'] for h in row['anchors']] != [a, b]):
        raise ValueError('Locus anchors disagree with winning insert')
    for i, (h, wing) in enumerate(zip(row['anchors'], wings)):
        qs, qe = h['query']
        if row['strand'] == '-':
            qs, qe = len(read) - qe, len(read) - qs
        clip = h['target'][0] if i else len(wing) - h['target'][1]
        if clip != h['clip'] or (qs - clip if i else qe + clip) != h['cut']:
            return
    sides = [_outer_side(a, w, read, origin, row["strand"]) for a, w, origin in
             zip(row["anchors"], wings, (span[0] - len(wings[0]), span[1]))]
    if all(sides):
        return dict(molecule_id=row.get("molecule_id", row["id"]), molecule_sha256=_sequence_digest(read), sides=sides)


def _probe_words(molecules):
    return {p['word'] for m in molecules for side in m['sides'] for p in side['probes']}


def _batch_locus_census(jobs, found, wings, pools, baseline):
    """Share one census across potential rescues/merged jobs. This is a word
    location cache, not a vote, certificate, or change to the polishing plan.
    Final winners (including late attempt reads) must still replay their CIGARs.
    """
    from types import SimpleNamespace
    from FamilyTools import fast_file_fingerprint
    from TandemTail import genomic_unique, seal

    if not baseline:
        return {}
    by_job = {}
    for job in jobs:
        name, directory = job['job_name'], Path(job['job_dir'])
        rows = found.get(name, [])
        info = job.get('gap_info') or {}
        if not rows or not job.get('chromosome') or 'start' not in info:
            continue
        requested = info.get('internal_islands') or job.get('certify_locus')
        # Locus proof cannot override the strict edge-consensus guard.
        if not requested and (all(r.get("anchor_mode") == EDGE_RESCUE for r in rows)
                              or sum(r['length'] > 0 for r in rows) < 12):
            continue
        choice = choose_reads(original_molecules([dict(r) for r in rows], SimpleNamespace(out=directory)))
        if not choice or choice[0]['length'] <= 0:
            continue
        seed, group, alternatives = choice
        if not requested and seed.get("anchor_mode") == EDGE_RESCUE:
            continue
        if not requested:
            # Only non-unanimous repetitive seeds can be withheld. Ordinary jobs
            # contribute no words and incur no full-baseline lookup.
            if (all(r['seq'] == seed['seq'] for r in group) and len(group) > 1
                    or _top_kmer_fraction(seed['seq']) < REPEAT_TOP_KMER_FRAC):
                continue
            originals = tuple(next(fasta(directory / f'seq{s}.fasta'))[1] for s in ('left','right'))
            if assess_read_bridge(seed, group, alternatives, originals, seed['seq'],
                                  'low_complexity_not_polished')['decision'] == 'pass':
                continue
        span = [info['start'] - 1, info['end']]
        words = set()
        for row in group:
            raw = _seek_record(pools[row['platform']], row['record_offset'], row['id'], row['molecule_sha256'])
            nomination = _nominate_molecule(row, raw, wings[name], span)
            if nomination:
                words.update(_probe_words([nomination]))
        if words:
            by_job[name] = words
    if not by_job:
        return {}
    if not Path(baseline).is_file() or Path(baseline).stat().st_size == 0:
        raise ValueError("Missing or empty baseline genome for batched probe census")
    digest = fast_file_fingerprint(baseline)
    locations = genomic_unique(baseline, set.union(*by_job.values()), locations=True)
    result = {}
    for name, words in by_job.items():
        cache = dict(baseline_sha256=digest, locations={w: locations.get(w) for w in words})
        result[name] = dict(cache, sha256=seal(cache))
    return result


def _certify_locus(base, wings, group, local, cache):
    from FamilyTools import content_hash, fast_file_fingerprint
    from TandemTail import genomic_unique, placed

    path = base.tandem_baseline
    span, chrom = base.gap_span0, base.chromosome
    if not (len(span) == 2 and 0 <= span[0] < span[1] and chrom):
        raise ValueError("Invalid gap locus")
    if not Path(path).is_file() or Path(path).stat().st_size == 0:
        raise ValueError("Missing or empty baseline genome for locus proof")
    stat_digest = fast_file_fingerprint(path)
    proof_digest = content_hash(path)
    expected_base = getattr(base, 'locus_baseline_sha256', None)
    if expected_base is not None and expected_base != stat_digest and expected_base != proof_digest:
        raise ValueError("Baseline changed since search preparation")
    nominations = [m for row in group if (m := _nominate_molecule(row, local[row['platform'], row['id']], wings, span))]
    words = _probe_words(nominations)
    if cache is not None and cache['baseline_sha256'] not in (stat_digest, proof_digest):
        raise ValueError('Changed read bridge locus census')
    cached = cache['locations'] if cache is not None else {}
    locations = {w: cached[w] for w in words & cached.keys()}
    missing = words - locations.keys()
    if missing:
        locations.update(genomic_unique(path, missing, locations=True))
    certified = []
    for m in nominations:
        for side in m['sides']:
            side['probes'] = hits = [p for p in side['probes'] if tuple(locations.get(p['word']) or ()) ==
                                     (chrom, p['baseline_start0'])]
            if not all(placed([(p[key], p['word']) for p in hits], locations)
                       for key in ('oriented_read_start0', 'baseline_start0')):
                break
        else:
            certified.append(m)
    return dict(policy='outer-probes-v1', baseline_sha256=proof_digest, chromosome=chrom,
                gap_span0=list(span), molecules=certified)


def read_bridge(search, base, wings):
    from ExtensionFamilies import read_json

    if search.winner or search.status not in {
        "exhausted",
        "round_limit",
        "length_limit",
        "terminal",
    }:
        return None
    directory = Path(base.out)
    local = {}
    polish_local = {}
    source_locations = {}
    default_platform = getattr(base, "data_type", "ont")
    patterns = (
        "*.extensionReads.*.fa",
        "extensionReads.*.fa",
        "*.minimumThresholdExtensionReads.*.fa",
        "minimumThresholdExtensionReads.*.fa",
        "*.kmer.Reads.*.fa",
        "kmer.Reads.*.fa",
    )
    for family in search.families.values():
        for n in range(1, family.attempts + 1):
            attempt = directory / "attempts" / str(search.order[family.key]) / str(n)
            reads = attempt / "reads"
            reads_stage = reads / "stage.json"
            if not reads_stage.is_file():
                continue
            receipt = read_json(reads_stage)
            seen_files = set()
            for pattern in patterns:
                for file in sorted(reads.glob(pattern)):
                    if file in seen_files or not file.is_file() or file.stat().st_size == 0:
                        continue
                    seen_files.add(file)
                    from FamilyTools import content_hash

                    expected = receipt.get("files", {}).get(file.name)
                    if expected != content_hash(file):
                        raise ValueError("Changed selected reads")
                    platform = _platform_from_filename(file.name, default_platform)
                    for k, s, offset in located_fasta(file):
                        if (platform, k) in local and local[platform, k] not in (
                            s,
                            rc(s),
                        ):
                            raise ValueError("Conflicting molecule sequences: " + k)
                        source_locations.setdefault((platform, k), (str(file.relative_to(directory)), offset))
                        local.setdefault((platform, k), s)

    budget = search.max_length
    if wings is None:
        wings = windows(base.seqleft, base.seqright, int(base.edge))

    alternatives = {}
    baseline = getattr(base,"tandem_baseline",None)
    plan_rows = []
    cache = None
    read_plan_path = getattr(base, "read_bridge_plan", None)
    if read_plan_path and Path(read_plan_path).is_file():
        rplan = read_json(Path(read_plan_path))
        if rplan.get("schema") != "degap-read-bridge-plan-v2" or rplan.get("wings") != list(map(sha, wings)):
            raise ValueError("Read bridge plan flank mismatch")
        cache = rplan.get('locus_census') if baseline else None
        if cache is not None:
            from FamilyTools import fast_file_fingerprint
            from TandemTail import seal
            if (cache['sha256'] != seal({k:v for k,v in cache.items() if k != 'sha256'})
                    or cache['baseline_sha256'] != fast_file_fingerprint(baseline)):
                raise ValueError('Changed read bridge locus census')
        pools = rplan.get("pools", {})
        pool_paths = {}
        for p, meta in pools.items():
            ppath = _resolve_read_pool(base, directory, p)
            _verify_pool(ppath, meta)
            pool_paths[p] = ppath
        for cand in rplan.get("candidates", []):
            p = cand["platform"]
            ppath = pool_paths[p]
            full_seq = _seek_record(ppath, cand["record_offset"], cand["id"], cand["molecule_sha256"])
            if (p, cand["id"]) in local and local[p, cand["id"]] not in (full_seq, rc(full_seq)):
                raise ValueError("Conflicting molecule sequences: " + cand["id"])
            source_locations.setdefault((p, cand["id"]), (str(ppath), cand["record_offset"]))
            local.setdefault((p, cand["id"]), full_seq)
            oriented = full_seq if cand["strand"] == "+" else rc(full_seq)
            lo, hi = (
                (cand["start"], cand["end"])
                if cand["strand"] == "+"
                else (len(full_seq) - cand["end"], len(full_seq) - cand["start"])
            )
            text = oriented[lo:hi]
            if sha(text) != cand["sha256"] or not re.fullmatch("[ACGT]+", text):
                raise ValueError("Unverified planned read bridge interval")
            plan_rows.append(dict(cand, seq=text))
        polish_paths = pool_paths
        if 'polishing_pools' in rplan:
            polish_paths = {}
            for p, entry in rplan['polishing_pools'].items():
                path = Path(entry['source'])
                _verify_pool(path, entry['binding'])
                polish_paths[p] = path
        for ptr in rplan.get("polishing_reads", []):
            p = ptr["platform"]
            ppath = pool_paths[p] if ptr.get("pool") == "working" else polish_paths[p]
            pseq = _seek_record(ppath, ptr["record_offset"], ptr["id"], ptr["sha256"])
            for store in (local, polish_local):
                if (p, ptr["id"]) in store and store[p, ptr["id"]] not in (pseq, rc(pseq)):
                    raise ValueError("Conflicting molecule sequences: " + ptr["id"])
            polish_local.setdefault((p, ptr["id"]), pseq)

    originals = None

    def _get_originals():
        nonlocal originals
        if originals is None:
            originals = tuple(next(fasta(path))[1] for path in (base.seqleft, base.seqright))
        return originals

    def _valid_candidate_overlap(row):
        if row["length"] > 0:
            return True
        orig = _get_originals()
        trim = row.get("right_trim") if row.get("right_trim") is not None else -row["length"]
        l_ov = row.get("left_overlap") if row.get("left_overlap") is not None else trim
        return verified_original_overlap(orig[0], orig[1], trim, l_ov)

    with TemporaryDirectory(dir=directory) as tmp:
        rows = []
        if local:
            # Scan attempt-selected reads not already reconstructed from read_bridge_plan.
            # Keep recruited polishing_reads in polish_local so they are never re-scanned.
            planned_keys = {(r["platform"], r["id"]) for r in plan_rows}
            local_pools = []
            for platform in ("hifi", "ont"):
                path = Path(tmp) / (platform + ".fa")
                with path.open("w") as out:
                    for (p, k), s in sorted(local.items()):
                        if p == platform and (p, k) not in planned_keys:
                            out.write(f">{k}\n{s}\n")
                if path.stat().st_size:
                    local_pools.append((platform, path))
            if local_pools:
                valid_planned = [r for r in plan_rows if _valid_candidate_overlap(r)]
                rows += scan_libraries(
                    local_pools,
                    {"gap": wings},
                    int(base.edge),
                    budget,
                    base.thread,
                    tmp,
                    baseline=baseline,
                    alternatives=alternatives,
                    _allow_edge=not _has_usable_ordinary(valid_planned),
                ).get("gap", [])
        # The selected-read pool above is temporary. Seal the offset and path
        # of the retained evidence record, not an offset into a deleted subset.
        from TandemTail import seal
        for row in rows:
            source, row['record_offset'] = source_locations[row['platform'], row['id']]
            if not Path(source).is_absolute():  # prepared pool is identified by platform
                row['record_path'] = source
        for plan in alternatives.get('gap', ()):
            source = plan['source']
            source['record_path'], source['record_offset'] = source_locations[source['platform'],source['id']]
            plan['sha256'] = seal({k:v for k,v in plan.items() if k!='sha256'})
        rows.extend(plan_rows)

        # Standalone single-gap fallback (when run without AutoGapfiller batch_read_plan):
        # scan working_hifi / working_ont directly if no spanning candidate was found yet.
        reads_info = getattr(base, "reads_info", None) or {}
        if not read_plan_path and reads_info and not _has_usable_ordinary([r for r in rows if _valid_candidate_overlap(r)]):
            direct_pools = []
            for platform in ("hifi", "ont"):
                wpath = reads_info.get("working_" + platform)
                if wpath and Path(wpath).is_file() and Path(wpath).stat().st_size > 0:
                    direct_pools.append((platform, Path(wpath).resolve()))
            if direct_pools:
                pool_map = dict(direct_pools)
                found_direct = scan_libraries(
                    direct_pools,
                    {"gap": wings},
                    int(base.edge),
                    budget,
                    base.thread,
                    tmp,
                    baseline=baseline,
                    alternatives=alternatives,
                ).get("gap", [])
                for cand in found_direct:
                    wpath = pool_map[cand["platform"]]
                    full_seq = _seek_record(wpath, cand["record_offset"], cand["id"], cand["molecule_sha256"])
                    local.setdefault((cand["platform"], cand["id"]), full_seq)
                rows.extend(found_direct)
            if rows and direct_pools:
                preview = choose_reads([dict(r) for r in rows if _valid_candidate_overlap(r)])
                if preview and preview[0]["length"] > 0 and preview[0].get("anchor_mode") != EDGE_RESCUE:
                    ptrs = _recruit_polishing_pointers(
                        direct_pools,
                        {"gap": preview[0]["seq"]},
                        {"gap": {r["id"] for r in rows}},
                        base.thread,
                        tmp,
                    ).get("gap", [])
                    pool_map = dict(direct_pools)
                    for ptr in ptrs:
                        pseq = _seek_record(pool_map[ptr["platform"]], ptr["record_offset"], ptr["id"], ptr["sha256"])
                        polish_local.setdefault((ptr["platform"], ptr["id"]), pseq)

        search.tandem_alternatives = alternatives.get('gap',[])
        # Drop unverified negative-overlap candidates BEFORE choose_reads() so they
        # cannot outrank and shadow valid positive spanning bridges.
        rows = [r for r in rows if _valid_candidate_overlap(r)]
        if not rows:
            return None
        choice = choose_reads(original_molecules(rows, base))
        if not choice:
            return None
        seed, group, alt = choice
        all_local = {**polish_local, **local}
        text, method = polish(
            seed,
            group,
            {} if seed.get("anchor_mode") == EDGE_RESCUE else all_local,
            base.thread,
            tmp,
            [k for a in alt for k in a["molecules"]],
        )
        if budget is not None and len(text) > budget:
            text, method = seed["seq"], "over_budget_consensus"
        done = method in CONSENSUS_METHODS
        candidate = dict(seed, seq=text)
        evidence = dict(
            bridge_method="spanning_read_consensus"
            if len(group) > 1 and done
            else "spanning_read_single",
            confidence_tier="multi_molecule"
            if len(group) > 1
            else "single_strong_anchor",
            support_reads=len(group),
            source=summary(seed),
            supporting_molecules=[summary(c) for c in group],
            alternative_clusters=alt,
            polish_method=method,
            delivered_insert_sha256=sha(text if seed["length"] > 0 else ""),
            selection_reason="HiFi support, independent molecules, mean identity, anchor bp, MAPQ, stable identifier",
        )
        if seed.get("anchor_mode") == EDGE_RESCUE:
            evidence["anchor_mode"] = EDGE_RESCUE
            evidence["selection_reason"] = "Unique leading length band by independent molecules or sole strong HiFi/ONT read"
        orig = _get_originals()
        if seed["length"] > 0:
            # Mapping may use cropped gap-facing windows; assess/hash the original inputs.
            assessment = assess_read_bridge(seed, group, alt, orig, text, method)
            can_certify = assessment['decision'] == 'diagnostic_only' and seed.get('anchor_mode') != EDGE_RESCUE
            if (baseline and getattr(base, 'chromosome', None) and getattr(base, 'gap_span0', None)
                    and (can_certify or getattr(base, 'internal_islands', False)
                         or getattr(base, 'certify_locus', False))):
                assessment['locus_proof'] = _certify_locus(base, wings, group, all_local, cache)
                assessment.update(_read_decision(assessment, method))
            evidence['assessment'] = assessment
            if assessment['decision'] == 'diagnostic_only':
                del evidence['delivered_insert_sha256']
                search.diagnostic_bridge = evidence
                return None
        else:
            trim = seed.get("right_trim") if seed.get("right_trim") is not None else -seed["length"]
            l_ov = seed.get("left_overlap") if seed.get("left_overlap") is not None else trim
            if not verified_original_overlap(orig[0], orig[1], trim, l_ov):
                return None
            neg_assessment = assess_negative_overlap_conflict(seed, group, alt)
            if neg_assessment["decision"] == "diagnostic_only":
                return None
        return candidate, evidence


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--broker-guardian":
        _broker_guardian_main(int(sys.argv[2]))
        sys.exit(0)
    if len(sys.argv) >= 3 and sys.argv[1] == "--standalone-guardian":
        _standalone_guardian_main(int(sys.argv[2]))
        sys.exit(0)
