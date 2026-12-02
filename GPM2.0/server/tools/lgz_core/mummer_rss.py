"""Internal Linux supervisor: return the native command's exit code and wait4 RSS.

Run under isolated system Python (-I -S). Native cwd, env, argv and stdio
are inherited unchanged. The caller owns and cancels the entire process group.
"""
import os
import signal
import subprocess
import sys


def main():
    fd = int(sys.argv[1])
    child = None
    cancelled = False

    def terminate(signum, frame):
        nonlocal cancelled
        cancelled = True
        if child is not None:
            child.kill()

    signal.signal(signal.SIGTERM, terminate)
    with subprocess.Popen(sys.argv[2:]) as child:
        if cancelled:  # Signal delivered during spawn, before child assignment.
            child.kill()
        _, status, resources = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        os.write(fd, f"{child.returncode} {resources.ru_maxrss * 1024}".encode('ascii'))


if __name__ == '__main__':
    main()
