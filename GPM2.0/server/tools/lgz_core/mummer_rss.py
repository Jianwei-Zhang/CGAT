"""Internal Linux supervisor: return the native command's exit code and wait4 RSS.

Run under isolated system Python (-I -S). Native cwd, env, argv and stdio
are inherited unchanged. The caller owns and cancels the entire process group.
"""
import os
import signal
import subprocess
import sys


def group_memory(group, proc='/proc', *, membership=None):
    """RSS/HWM in bytes of this supervisor's verified direct children, or unknown.

    Use only the registered session leader's child list, never a node-wide PID
    scan. Pin each child's proc directory across the stat and status reads so a
    PID reuse cannot splice two processes' evidence together.
    """
    try:
        leader = os.open(f'{proc}/{group}', os.O_RDONLY | os.O_DIRECTORY)
        try:
            with os.fdopen(os.open('stat', os.O_RDONLY, dir_fd=leader), 'rb') as stat:
                fields = stat.read().rsplit(b')', 1)[1].split()
                if tuple(map(int, fields[1:4])) != (os.getpid(), group, group):
                    return None
            with os.fdopen(os.open(f'task/{group}/children', os.O_RDONLY, dir_fd=leader), 'rb') as children:
                pids = list(map(int, children.read().split()))
        finally:
            os.close(leader)
        if not pids:
            return None
        total_rss = total_hwm = total_private = 0
        seen = 0
        for pid in pids:
            try:
                fd = os.open(f'{proc}/{pid}', os.O_RDONLY | os.O_DIRECTORY)
            except OSError:
                continue
            try:
                with os.fdopen(os.open('stat', os.O_RDONLY, dir_fd=fd), 'rb') as stat:
                    fields = stat.read().rsplit(b')', 1)[1].split()
                    if tuple(map(int, fields[1:4])) != (group, group, group):
                        return None
                with os.fdopen(os.open('status', os.O_RDONLY, dir_fd=fd), 'rb') as status:
                    sizes = {k: int(v) * 1024 for k, v, unit in
                             (line.split() for line in status if line.startswith((b'VmRSS:', b'VmHWM:')))
                             if unit == b'kB'}
                if membership is not None:
                    with os.fdopen(os.open('cgroup', os.O_RDONLY, dir_fd=fd)) as cg:
                        if not any((not c or 'memory' in c.split(',')) and m == membership
                                   for _, c, m in (line.rstrip().split(':', 2) for line in cg)):
                            return None
                    with os.fdopen(os.open('smaps_rollup', os.O_RDONLY, dir_fd=fd), 'rb') as roll:
                        mem = {k: int(v)*1024 for k,v,u in (row.split() for row in roll if
                               row.startswith((b'Rss:', b'Anonymous:', b'Private_Dirty:', b'Private_Clean:'))) if u == b'kB'}
                    # Lower bound on the intersection: anonymous AND private resident.
                    total_private += max(0, mem[b'Private_Dirty:'] + mem[b'Private_Clean:'] + mem[b'Anonymous:'] - mem[b'Rss:'])
                total_rss += sizes[b'VmRSS:']
                total_hwm += sizes[b'VmHWM:']
                seen += 1
            finally:
                os.close(fd)
        if not seen:
            return None
        return (total_rss, total_hwm, total_private) if membership is not None else (total_rss, total_hwm)
    except (OSError, KeyError, IndexError, ValueError):  # Not spawned, exited, or /proc restricted.
        return None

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
