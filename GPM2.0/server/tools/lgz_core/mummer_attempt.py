"""One generation owns its scratch and command pipes; no coordinator PID signaling."""

from contextvars import ContextVar
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

current = ContextVar("adaptive_mummer_attempt", default=None)
SUPERVISOR = Path(__file__).with_name("mummer_lease.py")


class PreemptedForMemory(Exception):
    pass


class NeedsNativePermit(Exception):
    pass


def capable():
    if not sys.platform.startswith("linux"):
        return False
    try:
        return (
            subprocess.run(
                [sys.executable, "-I", "-S", str(SUPERVISOR), "--check"], start_new_session=True, timeout=3
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


class Attempt:
    def __init__(self, gate, task):
        self.gate = gate
        self.task = task
        self.path = self.identity = None
        self.group = self.pipe = None
        self.serial = 0
        self.started = time.monotonic()
        self.io_budget = self.cpu_us = 0
        self.rss = self.peak = self.private = 0
        self.measured = 0
        self.phase = "checking"
        self.requested = False

    def scratch(self, parent, label):
        if self.io_budget:
            raise NeedsNativePermit()
        self.path = Path(tempfile.mkdtemp(prefix=f"{label}.g{self.task.generation}.", dir=parent))
        st = self.path.lstat()
        self.identity = (st.st_dev, st.st_ino)
        return self.path

    def cleanup(self):
        if self.group is not None or self.path is None:
            raise RuntimeError("unverified attempt cleanup")
        st = self.path.lstat()
        if (st.st_dev, st.st_ino) != self.identity:
            raise RuntimeError("attempt directory identity changed")
        shutil.rmtree(self.path)

    def commit(self):
        with self.gate.lock:
            if self.gate.cancel.is_set():
                raise RuntimeError("MUMmer collection cancelled before publication")
            if self.group is not None or self.requested:
                raise RuntimeError("publication has outstanding command")
            self.phase = "committing"

    def execute(self, command, cwd, out, err, cancel):
        with tempfile.TemporaryFile() as report:
            read, write = os.pipe()
            os.set_blocking(write, False)
            try:
                worker = subprocess.Popen(
                    [sys.executable, "-I", "-S", str(SUPERVISOR), str(report.fileno()), str(read), *command],
                    pass_fds=(report.fileno(), read),
                    cwd=cwd,
                    stdout=out,
                    stderr=err,
                    start_new_session=True,
                )
            except BaseException:
                os.close(write)
                raise
            finally:
                os.close(read)
            try:
                with self.gate.lock:
                    self.seen_at = time.monotonic()
                    self.phase = "building"
                    self.group = worker.pid
                    self.pipe = write
                    self.serial += 1
                while worker.poll() is None:
                    if cancel is not None and cancel.is_set():
                        break
                    try:
                        worker.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                # Removing the published FD and closing it serialize with request();
                # EOF is a cancellation, including on exceptions in this worker.
                with self.gate.lock:
                    self.pipe = None
                    self.phase = "reaping"
                os.close(write)
                worker.wait(timeout=10)
            if worker.returncode:
                raise RuntimeError("attempt supervisor failed; retain scratch")
            report.seek(0)
            code, peak, evicted, cpu_us = map(int, report.read().split())
            try:
                os.killpg(worker.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise RuntimeError("cannot verify group exit; retain scratch")
            with self.gate.lock:
                self.cpu_us += cpu_us
                requested = self.requested
                self.requested = False
                self.group = None
                self.peak = max(self.peak, peak)
                self.rss = self.private = 0
                self.phase = "validating"
            if cancel is not None and cancel.is_set():
                raise RuntimeError("MUMmer partition cancelled")
            if requested and evicted:
                raise PreemptedForMemory()
            return code, peak


def scratch(parent, label):
    attempt = current.get()
    if attempt:
        return attempt.scratch(parent, label)
    path = parent / label
    path.mkdir()
    return path
