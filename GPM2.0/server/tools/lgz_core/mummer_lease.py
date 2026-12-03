"""Linux attempt supervisor. Run -I -S in a fresh session, never in the coordinator.

Single waiter/subreaper: an unreaped direct child cannot have its PID reused.
Never send a signal to a numeric group after the session leader has exited.
"""

import ctypes
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time


def subreaper():
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot own native descendants")


def main():
    subreaper()
    if sys.argv[1] == "--check":
        return
    report, control = map(int, sys.argv[1:3])
    group = os.getpid()
    assert os.getsid(0) == os.getpgrp() == group
    # Caught (not ignored) signals reset to default on exec.
    signal.signal(signal.SIGTERM, lambda *_: None)
    child = subprocess.Popen(sys.argv[3:])
    code = None
    peak = cpu_us = 0
    stop = None
    stop_at = None
    escaped = False
    children = Path(f"/proc/self/task/{group}/children")
    while True:
        try:
            pid, status, usage = os.wait4(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid:
            cpu_us += round((usage.ru_utime + usage.ru_stime) * 1_000_000)
            if pid == child.pid:
                code = child.returncode = os.waitstatus_to_exitcode(status)
                peak = usage.ru_maxrss * 1024
            continue
        if stop is None:
            if select.select([control], [], [], 0.02)[0]:
                stop = os.read(control, 1) or b"C"
                stop_at = time.monotonic()
                os.killpg(group, signal.SIGTERM)  # own live session; includes meter
            elif code is not None:
                # Native left a daemon. Do not publish, even on a zero exit.
                stop, stop_at, escaped = b"C", time.monotonic(), True
                os.killpg(group, signal.SIGTERM)
        else:
            if time.monotonic() - stop_at > 3:
                for pid in map(int, children.read_text().split()):
                    # Each PID belongs to an unreaped direct child (including adopted orphans).
                    if os.getpgid(pid) != group:
                        escaped = True
                    os.kill(pid, signal.SIGKILL)
            if time.monotonic() - stop_at > 7:
                raise RuntimeError("could not prove descendant reap; preserve attempt")
            time.sleep(0.01)
    if escaped or code is None:
        raise RuntimeError("uncontained descendant or missing native status")
    private = stop == b"E" and code in (-signal.SIGTERM, -signal.SIGKILL)
    os.write(report, f"{code} {peak} {int(private)} {cpu_us}".encode())


if __name__ == "__main__":
    main()
