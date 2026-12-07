"""Private, node-local admission service. Never recover reservations from the journal.

The coordinator must hold exclusive run ownership. Tasks are foreground process
groups: daemonization, setsid/setpgid by descendants, and passing the control
socket to unrelated processes are not supported. A new broker is not takeover.
"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass, field
from concurrent.futures import ThreadPoolExecutor
import errno
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import select
import signal
import socket
import selectors
import multiprocessing
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

if __package__:
    from .dynamic_resources import ResourceRequest, START_TTL, _observation, _tier, Observation, job_headroom, discover_sample, _DiscoveryCache, SAMPLE_TTL
else:
    from dynamic_resources import ResourceRequest, START_TTL, _observation, _tier, Observation, job_headroom, discover_sample, _DiscoveryCache, SAMPLE_TTL

__all__ = ['ResourceBroker', 'BrokerClient', 'BrokerUnavailableError', 'IsolatedSampler', 'OwnerSamples']

ADDRESS = 'CGAT_RESOURCE_BROKER'
TOKEN = 'CGAT_RESOURCE_TOKEN'
SCOPE = 'CGAT_RESOURCE_SCOPE'
MAX_LINE = 65536
FRAME_SECONDS = 2.0
MAX_CONNECTIONS = 64
HEARTBEAT_SECONDS = 2.0
PROBE_SECONDS = 5.0
_PENDING = object()
LINUX = sys.platform.startswith('linux')


class BrokerUnavailableError(RuntimeError):
    """A configured broker could not authorize or supervise this attempt."""


def _encode(row):
    return json.dumps(row, allow_nan=False, separators=(',', ':')).encode() + b'\n'


def _read(stream, limit=MAX_LINE):
    line = stream.readline(limit + 1) if limit is not None else stream.readline()
    if not line.endswith(b'\n') or (limit is not None and len(line) > limit):
        raise ValueError('incomplete or oversized broker message')
    row = json.loads(line.decode('utf8'))
    if not isinstance(row, dict):
        raise ValueError('expected object')
    return row


def _stat(pid):
    """(state, ppid, pgid, sid, ticks), None only on a verified lookup miss."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        if not Path('/proc/self/stat').is_file():
            raise ValueError('procfs unavailable')
        return None
    return fields[0], int(fields[1]), int(fields[2]), int(fields[3]), fields[19].decode('ascii')


def _peer(conn):
    if LINUX:
        pid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        row = _stat(pid)
        if not row:
            raise ValueError('peer exited')
        return pid, row[-1]
    return None


def _gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def _libc_call(name, *args):
    # Some packaged interpreters were built against headers predating pidfds,
    # even though the runtime libc/kernel expose both entrypoints.
    fn = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if fn is None:
        raise OSError(errno.ENOSYS, name)
    result = fn(*args)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def _pidfd_open(pid):
    return os.pidfd_open(pid) if hasattr(os, 'pidfd_open') else _libc_call('pidfd_open', pid, 0)


def _signal_fd(fd, sig, flags=0):
    if hasattr(signal, 'pidfd_send_signal'):
        signal.pidfd_send_signal(fd, sig, None, flags)
    else:
        _libc_call('pidfd_send_signal', fd, sig, None, flags)


def _safe_stat(pid):
    try:
        return _stat(pid)
    except (OSError, ValueError):
        return None


def _pidfd_alive(fd):
    if fd is None:
        return False
    try:
        _signal_fd(fd, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError as e:
        if e.errno in (errno.EINVAL, errno.ENOSYS):
            return False
        raise


def _is_descendant(pid, ancestor_pid, rows):
    cur = pid
    seen = set()
    for _ in range(64):
        if cur == ancestor_pid:
            return True
        if cur in seen or cur <= 1:
            return False
        seen.add(cur)
        row = rows.get(cur)
        if not row:
            return False
        cur = row[1]
    return False


@dataclass
class _Attempt:
    scope: str
    peer: tuple | None
    deadline: float
    pid: int | None = None
    ticks: str | None = None
    guarded: bool = False
    cancelled: bool = False
    pidfd: int | None = None

    guardian_fd: int | None = None
    last_beat: float = 0
    cancel_at: float = 0
    prep_id: str | None = None
    attempt_key: tuple | None = None
    pinned_members: dict = field(default_factory=dict)

    def close(self):
        for fd in (self.pidfd, self.guardian_fd):
            if fd is not None:
                os.close(fd)
        for fd in list(self.pinned_members.values()):
            try:
                os.close(fd)
            except OSError:
                pass
        self.pinned_members.clear()

    def peer_gone(self):
        if self.peer:
            row = _safe_stat(self.peer[0])
            return not row or row[-1] != self.peer[1] or row[0] in (b'Z', b'X')
        return False

    def _pin_member(self, mpid, mrow):
        key = (mpid, mrow[-1])
        if key in self.pinned_members:
            return
        try:
            mfd = _pidfd_open(mpid)
        except (ProcessLookupError, OSError):
            return
        mrow2 = _safe_stat(mpid)
        if not mrow2 or mrow2[2:4] != (self.pid, self.pid) or mrow2[-1] != mrow[-1]:
            os.close(mfd)
            return
        self.pinned_members[key] = mfd

    def _signal_pinned(self):
        any_alive = False
        for key, mfd in list(self.pinned_members.items()):
            try:
                _signal_fd(mfd, signal.SIGKILL)
                any_alive = True
            except ProcessLookupError:
                self.pinned_members.pop(key, None)
                try:
                    os.close(mfd)
                except OSError:
                    pass
            except OSError as e:
                if e.errno not in (errno.EINVAL, errno.ENOSYS):
                    raise
        return any_alive

    def signal_registered(self):
        if self.pid is None or self.pid <= 1 or self.pid == os.getpgrp():
            return
        if self.pidfd is not None:
            try:
                _signal_fd(self.pidfd, signal.SIGKILL, 1 << 2)  # PIDFD_SIGNAL_PROCESS_GROUP (Linux 6.9+)
                return
            except ProcessLookupError:
                if not LINUX or _gone(self.pid):
                    return
            except OSError as e:
                if e.errno not in (errno.EINVAL, errno.ENOSYS):
                    raise
        # Exceptional old-kernel (< 6.9), reaped-leader, or no-pidfd fallback:
        # require an active ownership anchor (live registered leader, live pinned
        # guardian, or previously pinned session member) before scanning /proc.
        # Never signal an unanchored numeric PGID that may belong to a later session.
        if LINUX:
            leader_row = _safe_stat(self.pid)
            leader_alive = (
                leader_row is not None
                and leader_row[2:4] == (self.pid, self.pid)
                and (self.ticks is None or leader_row[-1] == self.ticks)
                and (self.pidfd is None or _pidfd_alive(self.pidfd))
            )
            guardian_alive = (
                self.guardian_fd is not None
                and self.peer is not None
                and not self.peer_gone()
                and _pidfd_alive(self.guardian_fd)
            )
            # Prune dead pinned members and check whether any pinned member still anchors the group.
            pinned_anchor = False
            for key, mfd in list(self.pinned_members.items()):
                if _pidfd_alive(mfd):
                    pinned_anchor = True
                else:
                    self.pinned_members.pop(key, None)
                    try:
                        os.close(mfd)
                    except OSError:
                        pass
            if not leader_alive and not guardian_alive and not pinned_anchor:
                return
            leader_ticks = int(self.ticks) if self.ticks is not None else None
            my_pid = os.getpid()
            rows = {}
            try:
                entries = os.listdir('/proc')
            except OSError:
                entries = ()
            for entry in entries:
                if not entry.isdigit():
                    continue
                mpid = int(entry)
                if mpid <= 1 or mpid == my_pid:
                    continue
                mrow = _safe_stat(mpid)
                if mrow is not None:
                    rows[mpid] = mrow
            for mpid, mrow in rows.items():
                if mrow[2:4] != (self.pid, self.pid):
                    continue
                if mpid == self.pid:
                    if not leader_alive:
                        continue
                elif leader_ticks is not None and int(mrow[-1]) < leader_ticks:
                    continue
                if not leader_alive and not pinned_anchor:
                    # Guardian-only anchor: only pin verified descendants of the live guardian.
                    if not _is_descendant(mpid, self.peer[0], rows):
                        continue
                self._pin_member(mpid, mrow)
            if leader_alive and self.pidfd is not None:
                try:
                    _signal_fd(self.pidfd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as e:
                    if e.errno not in (errno.EINVAL, errno.ENOSYS):
                        raise
            self._signal_pinned()
            return
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@dataclass(frozen=True)
class _Preparation:
    ticket: str
    request: ResourceRequest
    owner: _Attempt


def _label(s):
    if not isinstance(s, str) or not s.strip() or len(s) > 512:
        raise ValueError('invalid label')
    return s


def _finish_fields(msg):
    status = _label(msg.get('exit_status', 'ok'))
    peak = msg.get('observed_peak_bytes')
    if peak is not None and (type(peak) is not int or peak < 0):
        raise ValueError('invalid observed peak')
    return status, peak


def _wait_seconds(n):
    if type(n) not in (int, float) or not 0 <= n <= 60:
        raise ValueError('invalid wait_seconds')
    return n


def _private_parent(path):
    """Trust only private owner-controlled leaves and non-replaceable ancestors."""
    if '..' in path.parts:
        raise ValueError('relative traversal in runtime path')
    for d in (*reversed(path.parents), path):
        try:
            info = d.lstat()
        except FileNotFoundError:
            d.mkdir(mode=0o700)
            info = d.lstat()
        mode = info.st_mode
        if (not stat.S_ISDIR(mode) or info.st_uid not in (0, os.getuid()) or
                mode & 0o022 and not (mode & stat.S_ISVTX and info.st_uid == 0)):
            raise ValueError('unsafe runtime directory ancestry')
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('runtime parent must be private (0700)')


def _can_supervise():
    if not LINUX:
        return False  # no proven full foreground completion on this platform
    try:
        fd = _pidfd_open(os.getpid())
        try:
            _signal_fd(fd, 0)
            return _stat(os.getpid()) is not None
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return False


_TIERS = {c.__name__: c for c in (job_headroom.FastSample, job_headroom.AdmissionSample,
                                  job_headroom.JobProcSample, job_headroom.ProcSample)}


@dataclass(frozen=True)
class IsolatedSampler:
    """Explicit opt-in: callback reads independently live external/shared data.

    Process-local mutable state is not an accounting authority across this
    boundary. Kernel discovery uses this path. Stateful owners use OwnerSamples.
    """
    callback: object
    start_method: str = 'spawn'

    def __call__(self):
        return self.callback()


class OwnerSamples:
    """Publish a current observation in the owner; never detach its authority."""
    deadline = 0

    def __init__(self, initial=None):
        self.publish(initial)

    def publish(self, value):
        obs = _observation(value)
        self._current = Observation(obs.sample, None if obs.accounted_live is None else dict(obs.accounted_live),
                                    obs.allocation_headroom_bytes)

    def __call__(self):
        return self._current

    read = __call__

    def close(self):
        pass


def _close_except(keep):
    for name in os.listdir('/proc/self/fd'):
        fd = int(name)
        if fd > 2 and fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass


def _parent_signal(parent, sig):
    if ctypes.CDLL(None).prctl(1, sig, 0, 0, 0) or os.getppid() != parent:
        raise RuntimeError('helper lost its owner')


def _kernel_scope():
    # The owner's cgroup may change after broker startup. Never label a sample
    # taken in the old namespace/hierarchy with the new allocation's budget.
    return [Path('/proc/self/cgroup').read_text(),
            *(os.stat('/proc/self/ns/' + ns).st_ino for ns in ('mnt', 'cgroup', 'pid'))]


def _probe_once(out, sampler, context, parent):
    os.setpgid(0, 0)
    _parent_signal(parent, signal.SIGKILL)
    _close_except({out.fileno()})
    os.environ.clear()
    os.environ.update(context['env'])
    try:
        if _kernel_scope() != context['scope']:
            raise ValueError('owner and probe allocation differ')
        obs = _observation(sampler())
        if _kernel_scope() != context['scope']:
            raise ValueError('probe allocation changed')
        value = None if obs.sample is None else {
            'tier': _tier(obs.sample), 'fields': tuple(obs.sample),
            'live': obs.accounted_live, 'allocation_room': obs.allocation_headroom_bytes}
        line = _encode({'value': value})
        if len(line) > MAX_LINE:
            raise ValueError('oversized sample')
    except Exception:
        line = b'{"value":false}\n'
    out.sendall(line)


def _sample_main(conn, sampler, parent, forked, timeout):
    # This process watches; it NEVER runs a potentially blocking probe itself.
    # Pin the probe leader until the final group signal, then reap adoptees.
    if forked:
        _close_except({conn.fileno()})
    dead = False
    def owner_lost(*_):
        nonlocal dead
        dead = True
    signal.signal(signal.SIGTERM, owner_lost)
    _parent_signal(parent, signal.SIGTERM)
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0):
        raise RuntimeError('probe watchdog requires subreaping')
    os.setsid()
    command = bytearray()
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    with conn:
        while not dead and os.getppid() == parent:
            if not select.select([conn], [], [], .05)[0]:
                continue
            chunk = conn.recv(MAX_LINE + 1 - len(command))
            command.extend(chunk)
            if not chunk or len(command) > MAX_LINE:
                return
            if not command.endswith(b'\n'):
                continue
            context = json.loads(command)
            command.clear()
            inp, out = socket.socketpair()
            with inp, out:
                watchdog = os.getpid()
                pid = os.fork()
                if pid == 0:
                    try:
                        _probe_once(out, sampler, context, watchdog)
                    finally:
                        os._exit(0)
                out.close()
                os.setpgid(pid, pid)
                end = time.monotonic() + timeout
                frame = bytearray()
                try:
                    while not dead and os.getppid() == parent and time.monotonic() < end:
                        ready = select.select([conn, inp], [], [], .05)[0]
                        if conn in ready:  # EOF or protocol violation during probe
                            return
                        if inp in ready:
                            data = inp.recv(MAX_LINE + 1 - len(frame))
                            if not data or len(frame) + len(data) > MAX_LINE:
                                return
                            frame.extend(data)
                            if frame.endswith(b'\n'):
                                break
                    else:
                        return
                finally:
                    os.killpg(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    _drain_group(pid)
                try:
                    conn.sendall(frame)
                except (ConnectionResetError, BrokenPipeError):
                    return


def _same_definition(value, cls):
    other = type(value)
    return (other is cls or (other.__name__ == cls.__name__ and
            os.path.realpath(sys.modules[other.__module__].__file__) ==
            os.path.realpath(sys.modules[cls.__module__].__file__)))


def _broker_meter(sampler):
    if _same_definition(sampler, OwnerSamples):
        return sampler
    if _same_definition(sampler, _DiscoveryCache) or sampler is discover_sample:
        entry = getattr(sys.modules['__main__'], '__file__', '')
        sampler = IsolatedSampler(discover_sample, 'fork' if entry.startswith('<') else 'spawn')
    if not _same_definition(sampler, IsolatedSampler):
        raise ValueError('broker requires OwnerSamples or an explicitly IsolatedSampler; refusing detached callback')
    return _Meter(sampler)


class _Meter:
    def __init__(self, sampler):
        method = sampler.start_method
        if method not in ('spawn', 'fork') or (method == 'fork' and len(os.listdir('/proc/self/task')) != 1):
            raise ValueError('fork sampler requires a single-threaded owner')
        ctx = multiprocessing.get_context(method)
        self.conn, child = socket.socketpair()
        self.conn.setblocking(False)
        self.proc = ctx.Process(target=_sample_main, args=(child, sampler, os.getpid(), method == 'fork', PROBE_SECONDS), daemon=True)
        try:
            self.proc.start()
        except BaseException:
            self.conn.close()
            raise
        finally:
            child.close()
        self.deadline = self.refresh = 0
        self.frame = bytearray()
        self.value = None
        self.failed = False
        self.unconsumed = False
        self.context = None

    def expire(self):
        if self.deadline and time.monotonic() >= self.deadline:
            self.deadline = 0
            self.failed = True
            self.kill()

    def read(self, *, collect_only=False):
        self.expire()
        if self.failed:
            return False
        now = time.monotonic()
        try:
            if self.deadline:
                try:
                    chunk = self.conn.recv(MAX_LINE + 1 - len(self.frame))
                except BlockingIOError:
                    return _PENDING
                self.frame.extend(chunk)
                if not chunk or len(self.frame) > MAX_LINE:
                    raise ValueError('lost or oversized sample')
                if not self.frame.endswith(b'\n'):
                    return _PENDING
                value = json.loads(self.frame)['value']
                self.frame.clear()
                if isinstance(value, dict):
                    value = Observation(_TIERS[value['tier']](*value['fields']), value['live'], value['allocation_room'])
                self.value = value
                self.unconsumed = True
                self.refresh, self.deadline = now + .25, 0
            if collect_only:
                return _PENDING
            context = {'env': dict(os.environ), 'scope': _kernel_scope()}
            if self.context != context or (now >= self.refresh and not
                    (self.unconsumed and now < self.refresh + SAMPLE_TTL - .25)):
                frame = _encode(context)
                if len(frame) > MAX_LINE:
                    raise ValueError('oversized meter context')
                self.conn.sendall(frame)
                self.context = context
                self.deadline = now + PROBE_SECONDS
                return _PENDING
            self.unconsumed = False
            return self.value
        except (OSError, ValueError, KeyError, TypeError):
            self.failed = True
            return False

    def kill(self):
        # EOF/SIGTERM instruct the independent watchdog to drain its probe
        # group. Killing the watchdog first would orphan an in-flight probe.
        if self.proc.is_alive():
            self.proc.terminate()

    def close(self):
        self.conn.close()
        self.kill()
        end = time.monotonic()+2
        while self.proc.is_alive() and time.monotonic() < end:
            time.sleep(.01)
        if self.proc.is_alive():
            raise BrokerUnavailableError('sampler watchdog did not exit')
        self.proc.join()
        self.proc.close()


class _JournalError(BrokerUnavailableError):
    pass


class _Server:
    """One bounded event loop: incomplete frames and waiting admissions never
    occupy a handler thread. Make room for new control connections even when
    the incomplete-frame budget is full. A partial RPC owns no reservation.
    """
    def __init__(self, owner):
        self.owner = owner
        self.sel = selectors.DefaultSelector()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.clients = {}
        self.finishing = {}  # response socket -> guarded lease, protected by owner._live_lock
        self.lane = ThreadPoolExecutor(1, thread_name_prefix="resource-transitions")
        try:
            self.listener.bind(owner._address)
            self.listener.listen(MAX_CONNECTIONS)
            self.listener.setblocking(False)
            self.sel.register(self.listener, selectors.EVENT_READ)
        except BaseException:
            self.close()
            raise

    def drop(self, sock):
        with self.owner._live_lock:
            self.finishing.pop(sock, None)
        self.clients.pop(sock, None)
        try:
            self.sel.unregister(sock)
        except KeyError:
            pass  # complete frame: response-only socket
        sock.close()

    def close(self):
        self.lane.shutdown(wait=True, cancel_futures=True)
        for sock in list(self.clients):
            self.drop(sock)
        self.sel.close()
        self.listener.close()

    def serve(self):
        scan = 0
        active = monitor = None
        last_service = time.monotonic()
        while not self.owner._stop.is_set() or active is not None:
            for key, _ in self.sel.select(0.025):
                sock = key.fileobj
                if sock is self.listener:
                    for _ in range(MAX_CONNECTIONS):
                        try:
                            conn, _ = sock.accept()
                        except BlockingIOError:
                            break
                        if len(self.clients) >= MAX_CONNECTIONS:
                            idle = next((s for s, state in self.clients.items() if state[2] is None), None)
                            if idle is None:
                                conn.close()
                                continue
                            self.drop(idle)
                        conn.setblocking(False)
                        self.clients[conn] = [time.monotonic() + FRAME_SECONDS, bytearray(), None]
                        self.sel.register(conn, selectors.EVENT_READ)
                elif sock in self.clients:
                    self.handle(sock)
            now = time.monotonic()
            if now - last_service > HEARTBEAT_SECONDS / 2:
                self.owner._service_resumed = now  # server pause is not proof of peer failure
            self.owner._selector_tick = last_service = now
            if active and active[0].done():
                future, sock, msg, peer, end = active
                active = None
                row = future.result()
                if row['status'] == 'queued' and now < end:
                    self.clients[sock][2] = (min(end, now+.05), msg, peer, end)
                else:
                    self.send(sock, row)
            if self.owner._stop.is_set():
                # Do not lose an already committed terminal reply just because
                # the coordinator noticed zero leases before the next select.
                continue
            due = []
            for sock, (deadline, _, pending) in list(self.clients.items()):
                if pending is not None and pending[0] <= now:
                    due.append((sock, pending))
                elif pending is None and now >= deadline:
                    self.drop(sock)
            if now >= scan and (monitor is None or monitor.done()):
                if monitor is not None:
                    monitor.result()
                monitor = self.lane.submit(self.owner._monitor)
                scan = now + .1
            if due and active is None:
                sock, (_, msg, peer, end) = min(due, key=lambda item: item[1][0])
                self.clients[sock][2] = (math.inf, msg, peer, end)
                active = (self.lane.submit(self.dispatch, msg, peer), sock, msg, peer, end)

    def handle(self, sock):
        try:
            state = self.clients[sock]
            data = sock.recv(MAX_LINE + 1 - len(state[1]))
            if not data or state[2] or time.monotonic() >= state[0]:
                self.drop(sock)
                return
            state[1].extend(data)
            line = state[1]
            if len(line) > MAX_LINE:
                raise ValueError('oversized frame')
            if b'\n' not in line:
                return
            if not line.endswith(b'\n'):
                raise ValueError('invalid frame')
            msg = json.loads(line.decode('utf8'))
            if not isinstance(msg, dict):
                raise ValueError('expected object')
            token = msg.pop('token', None)
            if token is not None and (not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.owner._token.encode())):
                self.send(sock, {'status': 'denied', 'reason': 'invalid_token'})
                return
            end = time.monotonic() + _wait_seconds(msg.get('wait_seconds', 0))
            # One complete frame owns a response, including after SHUT_WR.
            self.sel.unregister(sock)
            peer = _peer(sock)
            if msg.get('op') == 'status':
                self.send(sock, self.dispatch(msg, peer))
            elif sum(v[2] is not None for v in self.clients.values()) >= MAX_CONNECTIONS-1:
                self.send(sock, {'status': 'denied', 'reason': 'broker_busy'})
            else:
                if msg.get('op') == 'finished':
                    # Once accepted, the guardian waits for our durable reply
                    # instead of polling status. This is not a lease refund.
                    _finish_fields(msg)
                    with self.owner._live_lock:
                        lease = None
                        if msg.get('lease_id') is not None:
                            lease = _label(msg['lease_id'])
                        elif msg.get('prep_id') is not None:
                            lease = self.owner._prep_leases.get(_label(msg['prep_id']))
                        a = self.owner._attempts.get(lease) if lease is not None else None
                        if a and a.guarded and a.peer == peer and (a.pid is None or _gone(a.pid)):
                            self.finishing[sock] = lease
                state[2] = (time.monotonic(), msg, peer, end)
        except (OSError, TypeError, ValueError, IndexError, RecursionError):
            self.send(sock, {'status': 'denied', 'reason': 'invalid_request'})

    def dispatch(self, msg, peer):
        try:
            return self.owner._dispatch(msg, peer)
        except _JournalError:
            return {'status': 'denied', 'reason': 'journal_failure'}
        except (KeyError, ValueError, TypeError, IndexError, OverflowError, OSError):
            return {'status': 'denied', 'reason': 'invalid_request'}

    def send(self, sock, row):
        try:
            sock.sendall(_encode(row))
        except OSError:
            pass
        finally:
            self.drop(sock)


# Keep even a slow local filesystem out of the owner's shutdown path. Only the
# append fd crosses exec. A lost acknowledgement is a durability error, never
# permission to reconstruct reservations from the diagnostic log.
_JOURNAL = """import ctypes,os,signal,socket,sys
if sys.platform.startswith('linux') and (ctypes.CDLL(None).prctl(1,signal.SIGKILL,0,0,0) or os.getppid()!=int(sys.argv[3])):
    sys.exit(1)
with socket.socket(fileno=int(sys.argv[1])) as sock, sock.makefile('rb') as src:
    fd=int(sys.argv[2])
    for line in src:
        try:
            if os.write(fd,line)!=len(line): raise OSError('short write')
            os.fsync(fd)
            sock.sendall(b'1')
        except OSError:
            break
"""


class _Journal:
    def __init__(self, path):
        _private_parent(path.parent)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or
                    st.st_uid != os.getuid() or st.st_nlink != 1):
                raise ValueError('journal must be a private regular file (0600)')
            self.sock, child = socket.socketpair()
            try:
                with child:
                    self.proc = subprocess.Popen([sys.executable, '-ISc', _JOURNAL, str(child.fileno()), str(fd), str(os.getpid())],
                                                 pass_fds=(child.fileno(), fd))
                self.sock.settimeout(0.8)
            except BaseException:
                self.sock.close()
                raise
        finally:
            os.close(fd)

    def write(self, line):
        self.sock.sendall(line)
        if self.sock.recv(1) != b'1':
            raise OSError('journal append not acknowledged')

    def close(self):
        self.sock.close()
        try:
            self.proc.wait(.5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(1)


class ResourceBroker:
    def __init__(self, ledger, *, runtime_dir: Path, journal_path: Path | None = None):
        self.ledger = ledger
        self.runtime_dir = Path(runtime_dir).absolute()
        self.journal_path = journal_path
        self._lock = threading.RLock()
        self._live_lock = threading.Lock()
        self._service_resumed = 0
        self._selector_tick = time.monotonic()
        self._prep = None
        self._attempts = {}
        self._prep_leases = {}
        self._ended = set()
        self._ended_preps = set()
        self._draining = False
        self._journal_error = None
        self._stop = threading.Event()
        self._token = secrets.token_urlsafe(32)

    def __enter__(self):
        if hasattr(self, '_server'):
            raise RuntimeError('broker is single-use')
        _private_parent(self.runtime_dir)
        parent = self.runtime_dir
        if len(os.fsencode(parent / 'rb-XXXXXXXX/s')) >= 96:
            parent = Path('/tmp')
        with ExitStack() as setup:
            directory = setup.enter_context(tempfile.TemporaryDirectory(prefix='rb-', dir=parent))
            self._address = str(Path(directory) / 's')
            path = self.journal_path or self.runtime_dir / (Path(directory).name + '.jsonl')
            self._journal = _Journal(Path(path).absolute())
            setup.callback(self._journal.close)
            self._capable = _can_supervise()
            self._source_sampler = self.ledger.sampler
            self._meter = _broker_meter(self._source_sampler) if self._capable else None
            if self._meter is not None:
                setup.callback(self._meter.close)
            self._server = _Server(self)
            setup.callback(self._server.close)
            os.chmod(self._address, 0o700)
            self._thread = threading.Thread(target=self._server.serve, name='resource-broker')
            self._thread.start()
            self._cleanup = setup.pop_all()
        return self

    def env_overlay(self, scope: str):
        return {ADDRESS: self._address, TOKEN: self._token, SCOPE: _label(scope)}

    def _record(self, op, **fields):
        line = _encode(dict(op=op, at=time.monotonic(), **fields))
        self._journal.write(line.replace(self._token.encode(), b'[redacted]'))

    def _log(self, op, **fields):
        if not self._journal_error:
            try:
                self._record(op, **fields)
                return
            except OSError as e:
                self._journal_error = e
                self._draining = True
        raise _JournalError('journal_failure') from self._journal_error

    def _finish(self, key, status, peak=None):
        self._log('finished', lease_id=key, exit_status=status, observed_peak_bytes=peak)
        self.ledger.finished(key, status=status, observed_peak_bytes=peak)
        with self._live_lock:
            attempt = self._attempts.pop(key)
            if attempt.prep_id is not None:
                self._prep_leases.pop(attempt.prep_id, None)
                self._ended_preps.add(attempt.prep_id)
            attempt.close()
        self._ended.add(key)

    def _monitor(self):
        with self._lock:
            now = time.monotonic()
            if self._meter is not None and self._meter.deadline:
                self._meter.read(collect_only=True)  # collect completed probes even if a requester leaves
            if self._prep:
                try:
                    if self._prep.owner.peer_gone() or now >= self._prep.owner.deadline:
                        self.ledger._withdraw(self._prep.request)
                        self._prep = None
                except (OSError, ValueError, IndexError):
                    self.ledger._withdraw(self._prep.request)
                    self._prep = None
            for key, a in list(self._attempts.items()):
                try:
                    lost = a.peer_gone()
                    if a.pid is None and (lost or now >= a.deadline):
                        # Reclaim an unstarted/expired lease cleanly without
                        # bricking unrelated tasks on the broker.
                        if not self._journal_error:
                            self._finish(key, 'start_timeout')
                        else:
                            self.ledger.finished(key, status='start_timeout')
                            with self._live_lock:
                                self._attempts.pop(key).close()
                            self._ended.add(key)
                        continue
                    with self._live_lock:
                        stalled = (a.guarded and now - self._selector_tick < HEARTBEAT_SECONDS/2
                                   and now - max(a.last_beat, self._service_resumed) >= HEARTBEAT_SECONDS
                                   and key not in self._server.finishing.values())
                        if lost or stalled:
                            a.cancelled = True
                    if a.cancelled and a.pid:
                        if not a.cancel_at:
                            a.cancel_at = now
                        if _gone(a.pid) and (not a.guarded or lost):
                            if not self._journal_error:
                                self._finish(key, 'cancelled')
                        elif not a.guarded or lost or stalled or now - a.cancel_at >= .4:
                            a.signal_registered()
                            if a.guardian_fd is not None and not lost:
                                _signal_fd(a.guardian_fd, signal.SIGCONT)  # let the pinned parent reap
                except (OSError, ValueError, IndexError, _JournalError):
                    a.cancelled = True

    @staticmethod
    def _identity(msg):
        pid, pgid = msg['pid'], msg['pgid']
        ticks = msg.get('start_ticks')
        if type(pid) is not int or type(pgid) is not int or pid <= 1 or pgid != pid:
            raise ValueError('invalid process group')
        if ticks is not None and (not isinstance(ticks, str) or not ticks.isascii() or not ticks.isdecimal()):
            raise ValueError('invalid process epoch')
        return pid, ticks

    def _bind(self, a, msg, guarded):
        pid, ticks = self._identity(msg)
        with ExitStack() as fds:
            fd = None
            try:
                fd = _pidfd_open(pid)
                fds.callback(os.close, fd)
            except OSError as e:
                if e.errno not in (errno.ENOSYS, errno.EINVAL):
                    raise
            row = _stat(pid)
            if not row or row[1:4] != (a.peer[0], pid, pid):
                raise ValueError('wrong process epoch, parent or session')
            if ticks is None:
                ticks = row[-1]
            elif row[-1] != ticks:
                raise ValueError('wrong process epoch, parent or session')
            guardian_fd = None
            if guarded:
                guardian_fd = _pidfd_open(a.peer[0])
                fds.callback(os.close, guardian_fd)
                if a.peer_gone():
                    raise ValueError('guardian epoch changed')
            a.pid, a.ticks, a.pidfd = pid, ticks, fd
            a.guarded, a.guardian_fd, a.last_beat = guarded, guardian_fd, time.monotonic()
            fds.pop_all()

    def _request(self, msg, peer):
        req = ResourceRequest(**{k: v for k, v in msg.items() if k not in ('op', 'wait_seconds', 'ready_group', 'prep_id')})
        if self._draining:
            return {'status': 'denied', 'reason': 'draining'}
        if not self._capable:
            return {'status': 'unsupported', 'reason': 'supervision_unavailable', 'detail': 'verified foreground containment is unavailable'}
        if self.ledger.sampler is not self._source_sampler:
            return {'status': 'denied', 'reason': 'sampling_authority_changed'}
        preparing = msg['op'] == 'prepare'
        if 'ready_group' in msg:
            row = _stat(peer[0])
            slot = self._prep
            if (not slot or msg.get('prep_id') != slot.ticket or req != slot.request or
                    not row or row[1] != slot.owner.peer[0] or row[-1] != peer[1] or slot.owner.peer_gone()):
                raise ValueError('no matching preparation slot')
            slot.owner.deadline = time.monotonic() + START_TTL
        reading = self._meter.read()
        if reading is _PENDING:
            return {'status': 'queued', 'reason': 'sampling', 'retry_after': .1}
        deadline = time.monotonic() + START_TTL
        a = _Attempt(req.scope, peer, deadline)
        key = None
        try:
            if 'ready_group' in msg:
                # Atomic private path: verify the *already waiting* direct child
                # before charging. No native exec before delivery of this grant.
                self._bind(a, msg['ready_group'], True)
            status, value = self.ledger._admit(req, reading, prepare_only=preparing,
                                               fair_turn_held=a.guarded)
            if preparing and self._prep is not None and status in ('ready', 'queued'):
                return {'status': 'queued', 'reason': 'preparation_slot', 'retry_after': .1}
            if status == 'ready':
                ticket = secrets.token_hex(16)
                self._prep = _Preparation(ticket, req, a)
                return {'status': 'ready', 'prep_id': ticket}
            if status != 'grant':
                return dict(status=status, **value)
            key = value.lease_id
            self._log('grant', **asdict(req), granted_cpu=value.cpu, lease_id=key,
                      epoch=value.epoch, source=value.source, headroom_bytes=value.headroom_bytes)
            if a.guarded:
                self.ledger.started(key, pid=a.pid, pgid=a.pid, start_ticks=a.ticks)
                self._log('started', lease_id=key, pid=a.pid, start_ticks=a.ticks)
            with self._live_lock:
                a.last_beat = time.monotonic()
                a.attempt_key = req.key
                self._attempts[key] = a
                if a.guarded:
                    prep_ticket = msg.get('prep_id')
                    if isinstance(prep_ticket, str) and prep_ticket:
                        a.prep_id = prep_ticket
                        self._prep_leases[prep_ticket] = key
                    self._prep = None  # now fully charged; next preparation may proceed
            return dict(status='grant', expires_mono=deadline, **asdict(value))
        finally:
            if key not in self._attempts:
                a.close()
                if key is not None:
                    self.ledger.finished(key, status='not_dispatched')

    def _dispatch(self, msg, peer):
        op = msg['op']
        if op == 'status':
            with self._live_lock:
                data = self.ledger.snapshot()
                data['draining'] |= self._draining
                data['supervision_available'] = self._capable
                if 'lease_id' in msg:
                    a = self._attempts.get(_label(msg['lease_id']))
                    if a and a.guarded and a.peer == peer:
                        a.last_beat = time.monotonic()
                    data['cancelled'] = not a or a.cancelled
                return dict(status='ok', **data)
        with self._lock:
            if self._stop.is_set():
                return {'status': 'denied', 'reason': 'draining'}
            if op in ('request', 'prepare'):
                return self._request(msg, peer)
            if op == 'release_prepare':
                if self._prep and self._prep.ticket == msg['prep_id']:
                    if peer != self._prep.owner.peer:
                        raise ValueError('wrong preparer')
                    self.ledger._withdraw(self._prep.request)
                    self._prep = None
                return {'status': 'ok'}
            if op == 'cancel':
                scope = _label(msg['scope'])
                disconnected = msg.get('disconnected', False)
                if type(disconnected) is not bool:
                    raise ValueError('invalid disconnected flag')
                if disconnected:
                    self._draining = True
                keys = self.ledger.cancel(scope)
                for key in keys:
                    self._attempts[key].cancelled = True
                self._log(op, scope=scope, count=len(keys))
                return dict(status='ok', cancelled=len(keys))
            if op == 'finished':
                status, peak = _finish_fields(msg)
                if msg.get('lease_id') is not None:
                    key = _label(msg['lease_id'])
                    if key in self._ended:
                        return {'status': 'ok'}
                    a = self._attempts[key]
                    if a.peer != peer:
                        raise ValueError('lease owner changed')
                elif msg.get('prep_id') is not None:
                    prep_id = _label(msg['prep_id'])
                    if prep_id in self._ended_preps:
                        return {'status': 'ok'}
                    key = self._prep_leases.get(prep_id)
                    if key is None:
                        if self._prep and self._prep.ticket == prep_id:
                            if peer != self._prep.owner.peer:
                                raise ValueError('wrong preparer')
                            self.ledger._withdraw(self._prep.request)
                            self._prep = None
                            self._ended_preps.add(prep_id)
                            return {'status': 'ok'}
                        raise KeyError(prep_id)
                    a = self._attempts[key]
                    if a.peer != peer:
                        raise ValueError('lease owner changed')
                    pid, ticks = self._identity(msg)
                    if a.pid != pid or (ticks is not None and a.ticks is not None and ticks != a.ticks):
                        raise ValueError('prepared lease identity mismatch')
                    if a.attempt_key is not None:
                        for idx, field in enumerate(('scope', 'attempt', 'stage')):
                            if field in msg and msg[field] != a.attempt_key[idx]:
                                raise ValueError('prepared lease request mismatch')
                else:
                    raise ValueError('missing lease_id or prep_id')
                if a.pid is not None and not _gone(a.pid):
                    return {'status': 'denied', 'reason': 'exit_unverified'}
                self._finish(key, status, peak)
                return {'status': 'ok'}
            key = _label(msg['lease_id'])
            a = self._attempts[key]
            if a.peer != peer:
                raise ValueError('lease owner changed')
            if op == 'started':
                identity = self._identity(msg)
                guarded = msg.get('guarded', False)
                if type(guarded) is not bool:
                    raise ValueError('invalid supervision mode')
                if a.pid is None:
                    self._bind(a, msg, guarded)
                    self.ledger.started(key, pid=a.pid, pgid=a.pid, start_ticks=a.ticks)
                    # Exposed grant: keep the pinned group even if this write fails.
                    try:
                        self._log(op, lease_id=key, pid=a.pid, start_ticks=a.ticks)
                    except _JournalError:
                        a.cancelled = True
                        raise
                    a.cancelled |= time.monotonic() >= a.deadline
                else:
                    if guarded != a.guarded:
                        raise ValueError('supervision mode changed')
                    if identity[0] != a.pid or (identity[1] is not None and identity[1] != a.ticks):
                        raise ValueError('lease identity changed')
                if a.cancelled or self._draining:
                    a.cancelled = True
                    return {'status': 'denied', 'reason': 'cancelled'}
            else:
                raise ValueError('unknown op')
            return {'status': 'ok'}

    def __exit__(self, *exc):
        with self._lock:
            self._draining = True
            for a in self._attempts.values():
                a.cancelled = True
        try:
            end = time.monotonic() + 3
            while time.monotonic() < end:
                self._monitor()
                with self._lock:
                    if self._prep is None and not any(a.pid and not (_gone(a.pid) and self._journal_error)
                               for a in self._attempts.values()):
                        break
                time.sleep(.025)
        finally:
            self._stop.set()
            self._thread.join()
            self._server.lane.shutdown(wait=True, cancel_futures=True)
            try:
                for a in self._attempts.values():
                    a.close()
                unresolved = len(self._attempts)
                try:
                    self._log('shutdown', unresolved=unresolved, preparation_pending=self._prep is not None)
                except _JournalError:
                    pass
            finally:
                self._cleanup.close()
        if unresolved or self._journal_error or self._prep is not None:
            reason = f'{unresolved} leases without exit proof or terminal record'
            if self._prep is not None:
                reason += '; unresolved preparation'
            if self._journal_error:
                reason += '; journal_failure'
            raise BrokerUnavailableError(reason) from exc[1]


class BrokerClient:
    def __init__(self, address, token, scope):
        self.address, self._token, self.scope = address, token, scope

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        if ADDRESS not in env:
            return None
        if not os.path.isabs(env[ADDRESS]):
            raise BrokerUnavailableError('incomplete broker configuration')
        return cls(env[ADDRESS], env.get(TOKEN, ''), env.get(SCOPE, ''))

    def _call(self, op, *, timeout=12, **fields):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(self.address)
                payload = dict(fields, op=op)
                if self._token:
                    payload['token'] = self._token
                sock.sendall(_encode(payload))
                if getattr(self, '_pulse', None):
                    # A local journal commit can be queued behind other valid
                    # commits. Renew caller liveness, never the RPC deadline.
                    end = time.monotonic() + timeout
                    while not select.select([sock], [], [], .15)[0]:
                        self._pulse()
                        if time.monotonic() >= end:
                            raise TimeoutError('broker acknowledgement timeout')
                    sock.settimeout(max(.001, end - time.monotonic()))
                with sock.makefile('rb') as reader:
                    row = _read(reader)
            expected = {'request': ('grant', 'queued'), 'prepare': ('ready', 'queued')}.get(op, ('ok',))
            if row.get('status') not in expected:
                raise BrokerUnavailableError(f"{op}: {row.get('reason', 'unexpected response')}")
            return row
        except TimeoutError as e:
            raise BrokerUnavailableError(f'{op}: broker timeout') from e
        except (OSError, ValueError, EOFError) as e:
            raise BrokerUnavailableError(f'{op}: broker unavailable') from e

    def _request_fields(self, fields):
        req = dict(fields)
        req.setdefault('scope', self.scope)
        _wait_seconds(req.pop('wait_seconds', 0))
        return asdict(ResourceRequest(**req))

    def acquire(self, req_dict, *, timeout_seconds=None, poll_interval=0.25):
        req = self._request_fields(req_dict)
        if timeout_seconds is not None and (not math.isfinite(timeout_seconds) or timeout_seconds < 0):
            raise ValueError('invalid admission timeout')
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        while True:
            left = 12 if deadline is None else min(12, deadline - time.monotonic())
            if left <= 0:
                raise BrokerUnavailableError('admission timeout')
            result = self._call('request', timeout=left, wait_seconds=min(.8*left, PROBE_SECONDS), **req)
            if result['status'] == 'grant':
                return result
            time.sleep(min(max(0.01, poll_interval), left))

    def started(self, lease_id, *, pid, pgid, start_ticks=None):
        if start_ticks is None and LINUX:
            row = _stat(pid)
            start_ticks = row[-1] if row else None
        self._call('started', lease_id=lease_id, pid=pid, pgid=pgid, start_ticks=start_ticks)

    def finished(self, lease_id, *, status='ok', observed_peak_bytes=None):
        self._call('finished', lease_id=lease_id, exit_status=status, observed_peak_bytes=observed_peak_bytes)

    def run_supervised(self, argv, *, req_dict, env=None, cwd=None, stdout=None, stderr=None):
        """Launch a private reaper, not a process-wide subreaper in the application.

        argv is fixed: reserve its declared desired CPU count or wait; never
        silently run an 8-thread command on an elastic 2-thread grant.
        """
        req = self._request_fields(req_dict)
        req['min_cpu'] = req['desired_cpu']
        if stdout == subprocess.PIPE or stderr == subprocess.PIPE:
            raise ValueError('provide an output file or DEVNULL; run_supervised does not return pipes')
        if isinstance(argv, (str, bytes)):
            raise ValueError('expected argv sequence')
        argv = [os.fsdecode(v) for v in argv]
        if not argv or not argv[0] or any('\x00' in v for v in argv):
            raise ValueError('invalid argv')
        if cwd is not None and not os.path.isdir(cwd):
            raise FileNotFoundError(cwd)
        return self._launch_guardian(argv, req, cwd, env, stdout, stderr)

    def _prepare(self, req):
        while True:
            row = self._call('prepare', wait_seconds=1, **req)
            if row['status'] == 'ready':
                return row['prep_id']
            time.sleep(.1)

    def _launch_guardian(self, argv, req, cwd, env, stdout, stderr):
        ticket = self._prepare(req)
        try:
            parent, child = socket.socketpair()
        except BaseException:
            self._call('release_prepare', prep_id=ticket)
            raise
        with parent, child:
            parent.settimeout(HEARTBEAT_SECONDS + 1)
            try:
                spec = _encode(dict(address=self.address, token=self._token, req=req, prep_id=ticket,
                                    caller_pid=os.getpid(), argv=argv))
                proc = subprocess.Popen([sys.executable, '-B', os.path.abspath(__file__), str(child.fileno())],
                                        pass_fds=(child.fileno(),), cwd=cwd, env=env,
                                        start_new_session=True, stdout=stdout, stderr=stderr)
            except BaseException:
                self._call('release_prepare', prep_id=ticket)  # no executable received the gate
                raise
            child.close()
            try:
                parent.sendall(spec)
                result = _guardian_result(parent)
                if 'error' in result:
                    raise BrokerUnavailableError(result['error'])
                return result['returncode'], result['receipt']
            except (OSError, ValueError, KeyError) as e:
                raise BrokerUnavailableError('lost process supervisor') from e
            finally:
                parent.close()
                # A stopped direct child is not dead. Wake it to see EOF and
                # reap; if permanently wedged, the broker retains its evidence.
                if proc.poll() is None:
                    proc.send_signal(signal.SIGCONT)
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired as e:
                    proc.kill()
                    proc.wait(1)
                    raise BrokerUnavailableError('supervisor drain timed out') from e
                finally:
                    if sys.exc_info()[0] is not None and proc.poll() is not None:
                        # Only withdraw a still-pending preparation after proving
                        # the guardian exited. Never refund a dispatched grant.
                        try:
                            self._call('release_prepare', prep_id=ticket)
                        except BrokerUnavailableError:
                            pass  # original failure wins; stale slot is not reusable


def _guardian_result(sock):
    # Only a complete heartbeat renews liveness; partial bytes do not extend
    # the deadline. A healthy, arbitrarily long command has no wall-time cap.
    buf = bytearray()
    deadline = time.monotonic() + HEARTBEAT_SECONDS + 1
    while True:
        pos = buf.find(b'\n')
        if pos >= 0:
            row = json.loads(buf[:pos])
            del buf[:pos+1]
            if not isinstance(row, dict):
                raise ValueError('invalid supervisor response')
            if row != {'heartbeat': True}:
                return row
            deadline = time.monotonic() + HEARTBEAT_SECONDS + 1
            continue
        left = deadline - time.monotonic()
        if left <= 0 or len(buf) >= MAX_LINE:
            raise BrokerUnavailableError('supervisor heartbeat expired or invalid')
        sock.settimeout(left)
        data = sock.recv(MAX_LINE - len(buf))
        if not data:
            raise BrokerUnavailableError('supervisor disconnected')
        buf.extend(data)


# Hold exec until the broker acknowledges the session identity. On guardian
# death before registration, the only writer closes and no native work starts.
_EXEC = '''import os,sys
fd=int(sys.argv[1]); go=os.read(fd,1); os.close(fd)
if go != b'1': sys.exit(125)
os.execvp(sys.argv[2],sys.argv[2:])'''


@contextmanager
def _watch_exit(pid):
    """Observe exit without reaping (and hence without releasing the PID)."""
    if hasattr(os, 'waitid') and hasattr(os, 'WNOWAIT'):
        yield lambda: os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    else:
        raise BrokerUnavailableError('non-reaping exit observation unavailable')


def _reap_adopted(leader):
    """After leader exit its orphans are now children of this private subreaper."""
    children = Path('/proc/thread-self/children').read_text().split()
    if str(leader) not in children:
        raise BrokerUnavailableError('cannot verify child census')
    failed = False
    for pid in map(int, children):
        if pid != leader:
            if os.getpgid(pid) != leader:
                raise BrokerUnavailableError('descendant left supervised group')
            _, status = os.waitpid(pid, os.WNOHANG)
            failed |= status != 0
    return len(children) == 1, failed


def _drain_group(pgid):
    end = time.monotonic() + 3
    while True:
        if LINUX:
            try:
                got, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                if _gone(pgid):
                    return
            else:
                if not got:
                    # No other reaper shares this private process. Even if an
                    # adopted child escaped the group its PID cannot recycle
                    # before our next wait. Catch further adoptions on repeat.
                    for pid in Path('/proc/thread-self/children').read_text().split():
                        os.kill(int(pid), signal.SIGKILL)
                else:
                    continue
        elif _gone(pgid):
            return  # non-Linux init reaps foreground-group orphans
        if time.monotonic() >= end:
            raise BrokerUnavailableError('process group did not drain')
        time.sleep(0.01)


def _run_guardian(control, spec):
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if not LINUX or ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise BrokerUnavailableError('subreaper unavailable')
    req = spec['req']
    client = BrokerClient(spec['address'], spec['token'], req['scope'])
    def pulse():
        try:
            control.sendall(_encode({'heartbeat': True}))
        except (BrokenPipeError, ConnectionResetError):
            pass  # finish the verified drain even if the caller has left
    client._pulse = pulse
    key = None
    reader, writer = os.pipe()
    try:
        proc = subprocess.Popen([sys.executable, '-ISc', _EXEC, str(reader), *spec['argv']],
                                start_new_session=True, pass_fds=(reader,))
    except BaseException:
        os.close(writer)
        raise
    finally:
        os.close(reader)
    failed = False
    complete = False
    try:
        group = dict(pid=proc.pid, pgid=proc.pid, start_ticks=_stat(proc.pid)[-1])
        with _watch_exit(proc.pid) as exited:
            while True:
                if select.select([control], [], [], 0)[0] or os.getppid() != spec['caller_pid']:
                    raise BrokerUnavailableError('caller disconnected before launch')
                control.sendall(_encode({'heartbeat': True}))
                grant = client._call('request', timeout=12, ready_group=group, prep_id=spec['prep_id'], **req)
                if grant['status'] == 'grant':
                    key = grant['lease_id']
                    break
                time.sleep(.1)
            leader_done = False
            launch = True
            while True:
                if select.select([control], [], [], 0 if launch else 0.1)[0] or os.getppid() != spec['caller_pid']:
                    client._call('cancel', scope=req['scope'], disconnected=True)
                    raise BrokerUnavailableError('caller disconnected')
                if client._call('status', timeout=2, lease_id=key)['cancelled']:
                    raise BrokerUnavailableError('attempt cancelled')
                control.sendall(_encode({'heartbeat': True}))
                if launch:
                    os.write(writer, b'1')
                    launch = False
                leader_done = leader_done or bool(exited())
                if leader_done:
                    complete, child_failed = _reap_adopted(proc.pid)
                    failed |= child_failed
                    if complete:
                        break
    finally:
        os.close(writer)
        os.killpg(proc.pid, signal.SIGKILL)
        rc = proc.wait(timeout=3)
        _drain_group(proc.pid)
        if failed and not rc:
            rc = 1
        # A cancelled/undelivered started acknowledgement may still have
        # registered the group. Send proof; the broker decides, not the peer.
        if key is not None:
            client.finished(key, status='ok' if complete and rc == 0 else 'failed')
    return dict(returncode=rc, receipt=grant)


def _guardian_main(fd):
    with socket.socket(fileno=fd) as control:
        try:
            with control.makefile('rb') as reader:
                spec = _read(reader, limit=None)  # private, direct-parent descriptor; argv is not an RPC
            result = _run_guardian(control, spec)
        except Exception as e:
            result = {'error': str(e) if isinstance(e, BrokerUnavailableError) else type(e).__name__}
        try:
            control.sendall(_encode(result))
        except OSError:
            pass


if __name__ == '__main__':
    _guardian_main(int(sys.argv[1]))
