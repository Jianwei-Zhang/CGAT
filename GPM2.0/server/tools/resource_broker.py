"""Private, node-local admission service. Never recover reservations from the journal.

The coordinator must hold exclusive run ownership. Tasks are foreground process
groups: daemonization, setsid/setpgid by descendants, and passing the control
socket to unrelated processes are not supported. A new broker is not takeover.
"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import asdict, dataclass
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
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time

if __package__:
    from .dynamic_resources import ResourceRequest, START_TTL
else:
    from dynamic_resources import ResourceRequest, START_TTL

__all__ = ['ResourceBroker', 'BrokerClient', 'BrokerUnavailableError']

ADDRESS = 'CGAT_RESOURCE_BROKER'
TOKEN = 'CGAT_RESOURCE_TOKEN'
SCOPE = 'CGAT_RESOURCE_SCOPE'
MAX_LINE = 65536
LINUX = sys.platform.startswith('linux')


class BrokerUnavailableError(RuntimeError):
    """A configured broker could not authorize or supervise this attempt."""


def _encode(row):
    return json.dumps(row, allow_nan=False, separators=(',', ':')).encode() + b'\n'


def _read(stream):
    line = stream.readline(MAX_LINE + 1)
    if not line.endswith(b'\n') or len(line) > MAX_LINE:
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

    def peer_gone(self):
        if self.peer:
            row = _stat(self.peer[0])
            return not row or row[-1] != self.peer[1] or row[0] in (b'Z', b'X')
        return False

    def signal_registered(self):
        # The coordinator is not the parent: it cannot pin the leader as a
        # zombie across a check-then-killpg. Signal the registered kernel
        # identity, not the current occupant of a numeric PID or PGID.
        if self.pidfd is None:
            return
        try:
            _signal_fd(self.pidfd, signal.SIGKILL, 1 << 2)  # PIDFD_SIGNAL_PROCESS_GROUP
            return
        except ProcessLookupError:
            return
        except OSError as e:
            if e.errno != errno.EINVAL:
                raise
        # Older kernels: pin group members individually; recheck the original
        # leader after collecting descriptors. Ambiguous orphans stay charged.
        fds = []
        try:
            for entry in Path('/proc').iterdir():
                if not entry.name.isdecimal():
                    continue
                pid = int(entry.name)
                row = _stat(pid)
                if not row or row[2:4] != (self.pid, self.pid):
                    continue
                try:
                    fd = _pidfd_open(pid)
                except ProcessLookupError:
                    continue
                fds.append(fd)
                if _stat(pid) != row:
                    os.close(fds.pop())
            _signal_fd(self.pidfd, 0)
            for fd in fds:
                try:
                    _signal_fd(fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        except ProcessLookupError:
            pass
        finally:
            for fd in fds:
                os.close(fd)


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 64

    def service_actions(self):
        # serve_forever calls this after *each connection*, not just on idle
        # polls. Do not rescan every active peer on every worker heartbeat.
        now = time.monotonic()
        if now >= getattr(self, '_next_scan', 0):
            self._next_scan = now + 0.1
            self.owner._monitor()


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        owner = self.server.owner
        try:
            msg = _read(self.rfile)
            token = msg.pop('token', None)
            if not isinstance(token, str) or not hmac.compare_digest(token.encode(), owner._token.encode()):
                reply = {'status': 'denied', 'reason': 'invalid_token'}
            else:
                peer = _peer(self.request)
                wait = float(msg.get('wait_seconds', 0))
                if not 0 <= wait <= 60:
                    raise ValueError('invalid wait')
                end = time.monotonic() + wait
                while True:
                    reply = owner._dispatch(msg, peer)
                    left = end - time.monotonic()
                    if reply['status'] != 'queued' or left <= 0:
                        break
                    time.sleep(min(0.25, left))
        except (ValueError, KeyError, OSError, TypeError, IndexError, OverflowError):
            reply = {'status': 'denied', 'reason': 'invalid_request'}
        try:
            self.wfile.write(_encode(reply))
        except OSError:
            if reply.get('status') == 'grant':
                # The peer may have received the lease. Freeze, do not refund.
                with owner._lock:
                    owner._draining = True


class ResourceBroker:
    def __init__(self, ledger, *, runtime_dir: Path, journal_path: Path | None = None):
        self.ledger = ledger
        self.runtime_dir = Path(runtime_dir).absolute()
        self.journal_path = journal_path
        self._lock = threading.RLock()
        self._attempts = {}
        self._ended = set()
        self._cancelled = set()
        self._draining = False
        self._stop = threading.Event()
        self._token = secrets.token_urlsafe(32)

    def __enter__(self):
        if hasattr(self, '_server'):
            raise RuntimeError('broker is single-use')
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = self.runtime_dir
        if len(os.fsencode(parent / 'rb-XXXXXXXX/s')) >= 96:
            parent = Path('/tmp')
        self._private = tempfile.TemporaryDirectory(prefix='rb-', dir=parent)
        self._address = str(Path(self._private.name) / 's')
        try:
            path = self.journal_path or self.runtime_dir / (Path(self._private.name).name + '.jsonl')
            self._journal = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600), 'ab', buffering=0)
            self._server = _Server(self._address, _Handler)
            os.chmod(self._address, 0o700)
            self._server.owner = self
            self._thread = threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True)
            self._thread.start()
        except BaseException:
            if hasattr(self, '_server'):
                self._server.server_close()
            if hasattr(self, '_journal'):
                self._journal.close()
            self._private.cleanup()
            raise
        return self

    def env_overlay(self, scope: str):
        return {ADDRESS: self._address, TOKEN: self._token, SCOPE: scope}

    def _record(self, op, **fields):
        line = _encode(dict(op=op, at=time.monotonic(), **fields))
        self._journal.write(line.replace(self._token.encode(), b'[redacted]'))

    def _finish(self, key, status, peak=None):
        self.ledger.finished(key, status=status, observed_peak_bytes=peak)
        a = self._attempts.pop(key)
        if a.pidfd is not None:
            os.close(a.pidfd)
        self._ended.add(key)
        self._record('finished', lease_id=key, exit_status=status, observed_peak_bytes=peak)

    def _monitor(self):
        with self._lock:
            for key, a in list(self._attempts.items()):
                try:
                    lost = a.peer_gone()
                    if lost or (a.pid is None and time.monotonic() >= a.deadline):
                        self._draining = a.cancelled = True
                    if a.cancelled and a.pid:
                        if _gone(a.pid) and not a.guarded:
                            self._finish(key, 'cancelled')
                        elif not a.guarded or lost:
                            a.signal_registered()
                except (OSError, ValueError, IndexError):
                    self._draining = True  # ambiguous scope: retain reservations

    def _request(self, msg, peer):
        with self._lock:
            if self._draining:
                return {'status': 'denied', 'reason': 'draining'}
        req = ResourceRequest(**{k: v for k, v in msg.items() if k not in ('op', 'wait_seconds')})
        status, value = self.ledger.request(req)
        with self._lock:
            if self._draining or req.scope in self._cancelled:
                if status == 'grant':
                    # Never exposed outside the owner, so no spawn was possible.
                    self.ledger.finished(value.lease_id, status='not_dispatched')
                return {'status': 'denied', 'reason': 'draining' if self._draining else 'cancelled'}
            if status != 'grant':
                return dict(status=status, **value)
            deadline = time.monotonic() + START_TTL
            self._attempts[value.lease_id] = _Attempt(req.scope, peer, deadline)
            self._record('grant', **asdict(req), granted_cpu=value.cpu, lease_id=value.lease_id,
                         epoch=value.epoch, source=value.source, headroom_bytes=value.headroom_bytes)
            return dict(status='grant', expires_mono=deadline, **asdict(value))

    def _dispatch(self, msg, peer):
        op = msg['op']
        if op == 'request':
            return self._request(msg, peer)
        with self._lock:
            if self._stop.is_set():
                return {'status': 'denied', 'reason': 'draining'}
            if op == 'status':
                data = self.ledger.snapshot()
                data['draining'] |= self._draining
                if 'lease_id' in msg:
                    a = self._attempts.get(msg['lease_id'])
                    data['cancelled'] = not a or a.cancelled
                return dict(status='ok', **data)
            if op == 'cancel':
                if msg.get('disconnected'):
                    self._draining = True
                self._cancelled.add(msg['scope'])
                keys = [k for k in self.ledger.cancel(msg['scope']) if k in self._attempts]
                for key in keys:
                    self._attempts[key].cancelled = True
                self._record(op, scope=msg['scope'], count=len(keys))
                return dict(status='ok', cancelled=len(keys))
            key = msg['lease_id']
            if op == 'finished' and key in self._ended:
                return {'status': 'ok'}
            a = self._attempts[key]
            if a.peer != peer:
                # Only the requester's direct, freshly exec'd guardian may
                # take ownership, once. Match both process epochs, not PID alone.
                row = _stat(peer[0]) if peer else None
                if (op != 'started' or not msg.get('guarded') or a.pid is not None
                        or not row or row[-1] != peer[1] or row[1] != a.peer[0] or a.peer_gone()):
                    raise ValueError('lease owner changed')
            if op == 'started':
                pid = msg['pid']
                if type(pid) is not int or pid <= 1 or msg['pgid'] != pid or os.getsid(pid) != pid:
                    raise ValueError('not a new session leader')
                ticks = msg.get('start_ticks')
                if LINUX:
                    try:
                        fd = _pidfd_open(pid)
                    except OSError as e:
                        if e.errno != errno.ENOSYS:
                            raise
                        fd = None
                    try:
                        row = _stat(pid)
                        if not row or row[1] != peer[0] or row[2] != pid or ticks != row[-1]:
                            raise ValueError('wrong process epoch or parent')
                        if not msg.get('guarded') and fd is None:
                            raise ValueError('requires a foreground guardian')
                        if a.pidfd is None and (a.pid is None or (a.pid, a.ticks) == (pid, ticks)):
                            a.pidfd, fd = fd, None
                    finally:
                        if fd is not None:
                            os.close(fd)
                elif not msg.get('guarded'):
                    raise ValueError('requires a foreground guardian')
                self.ledger.started(key, pid=pid, pgid=pid, start_ticks=ticks)
                a.peer, a.pid, a.ticks, a.guarded = peer, pid, ticks, bool(msg.get('guarded'))
                self._record(op, lease_id=key, pid=pid, start_ticks=ticks)
                if a.cancelled or time.monotonic() >= a.deadline or self._draining:
                    a.cancelled = True
                    return {'status': 'denied', 'reason': 'cancelled'}
            elif op == 'finished':
                # Even authenticated clients cannot release an unregistered or
                # still-present group, including one with a recycled leader.
                if not a.pid or not _gone(a.pid):
                    return {'status': 'denied', 'reason': 'exit_unverified'}
                self._finish(key, msg.get('exit_status', 'ok'), msg.get('observed_peak_bytes'))
            else:
                raise ValueError('unknown op')
            return {'status': 'ok'}

    def __exit__(self, *exc):
        with self._lock:
            self._draining = True
            for a in self._attempts.values():
                a.cancelled = True
        end = time.monotonic() + 3
        while time.monotonic() < end:
            self._monitor()
            with self._lock:
                if not any(a.pid for a in self._attempts.values()):
                    break
            time.sleep(0.025)
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        with self._lock:
            unresolved = len(self._attempts)
            for a in self._attempts.values():
                if a.pidfd is not None:
                    os.close(a.pidfd)
            self._record('shutdown', unresolved=unresolved)
            self._journal.close()
        self._private.cleanup()
        if unresolved and not exc[0]:
            raise BrokerUnavailableError(f'{unresolved} leases without exit proof; no automatic takeover')


class BrokerClient:
    def __init__(self, address, token, scope):
        self.address, self._token, self.scope = address, token, scope

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        if ADDRESS not in env:
            return None
        if not os.path.isabs(env[ADDRESS]) or not env.get(TOKEN):
            raise BrokerUnavailableError('incomplete broker configuration')
        return cls(env[ADDRESS], env[TOKEN], env.get(SCOPE, ''))

    def _call(self, op, *, timeout=12, **fields):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(self.address)
                sock.sendall(_encode(dict(fields, op=op, token=self._token)))
                with sock.makefile('rb') as reader:
                    row = _read(reader)
            if row.get('status') not in (('grant', 'queued') if op == 'request' else ('ok',)):
                raise BrokerUnavailableError(f"{op}: {row.get('reason', 'unexpected response')}")
            return row
        except (OSError, ValueError, EOFError) as e:
            raise BrokerUnavailableError(f'{op}: broker unavailable') from e

    def acquire(self, req_dict, *, timeout_seconds=None, poll_interval=0.25):
        req = dict(req_dict)
        req.setdefault('scope', self.scope)
        req['wait_seconds'] = 0
        if timeout_seconds is not None and (not math.isfinite(timeout_seconds) or timeout_seconds < 0):
            raise ValueError('invalid admission timeout')
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        while True:
            left = 12 if deadline is None else min(12, deadline - time.monotonic())
            if left <= 0:
                raise BrokerUnavailableError('admission timeout')
            result = self._call('request', timeout=left, **req)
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
        req = dict(req_dict, min_cpu=req_dict['desired_cpu'])
        req.setdefault('scope', self.scope)
        child_env = dict(os.environ if env is None else env)
        if stdout == subprocess.PIPE or stderr == subprocess.PIPE:
            raise ValueError('provide an output file or DEVNULL; run_supervised does not return pipes')
        grant = self.acquire(req)
        parent, child = socket.socketpair()
        with parent, child:
            proc = subprocess.Popen([sys.executable, '-B', os.path.abspath(__file__), str(child.fileno())],
                                    pass_fds=(child.fileno(),), cwd=cwd, env=child_env,
                                    start_new_session=True, stdout=stdout, stderr=stderr)
            child.close()
            try:
                parent.sendall(_encode(dict(address=self.address, token=self._token, req=req, grant=grant,
                                            caller_pid=os.getpid(),
                                            argv=[os.fsdecode(v) for v in argv])))
                with parent.makefile('rb') as reader:
                    result = _read(reader)
                if 'error' in result:
                    raise BrokerUnavailableError(result['error'])
                return result['returncode'], result['receipt']
            except (OSError, ValueError, KeyError) as e:
                raise BrokerUnavailableError('lost process supervisor') from e
            finally:
                parent.close()  # EOF orders the private supervisor to drain
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired as e:
                    raise BrokerUnavailableError('supervisor drain timed out') from e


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
    else:  # Darwin: register NOTE_EXIT while the pre-exec gate is still closed.
        with select.kqueue() as kq:
            event = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
                                  fflags=select.KQ_NOTE_EXIT)
            kq.control([event], 0, 0)
            yield lambda: kq.control([], 1, 0)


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
    if LINUX and ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise BrokerUnavailableError('subreaper unavailable')
    req = spec['req']
    client = BrokerClient(spec['address'], spec['token'], req['scope'])
    grant = spec['grant']
    key = grant['lease_id']
    reader, writer = os.pipe()
    try:
        proc = subprocess.Popen([sys.executable, '-c', _EXEC, str(reader), *spec['argv']],
                                start_new_session=True, pass_fds=(reader,))
    except BaseException:
        os.close(writer)
        raise
    finally:
        os.close(reader)
    failed = False
    complete = False
    try:
        ticks = _stat(proc.pid)[-1] if LINUX else None
        client._call('started', lease_id=key, pid=proc.pid, pgid=proc.pid, start_ticks=ticks, guarded=True)
        with _watch_exit(proc.pid) as exited:
            leader_done = False
            launch = True
            while True:
                if select.select([control], [], [], 0 if launch else 0.1)[0] or os.getppid() != spec['caller_pid']:
                    client._call('cancel', scope=req['scope'], disconnected=True)
                    raise BrokerUnavailableError('caller disconnected')
                if client._call('status', lease_id=key)['cancelled']:
                    raise BrokerUnavailableError('attempt cancelled')
                if launch:
                    os.write(writer, b'1')
                    launch = False
                leader_done = leader_done or bool(exited())
                if leader_done:
                    complete, child_failed = _reap_adopted(proc.pid) if LINUX else (True, False)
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
        client.finished(key, status='ok' if complete and rc == 0 else 'failed')
    return dict(returncode=rc, receipt=grant)


def _guardian_main(fd):
    with socket.socket(fileno=fd) as control:
        try:
            with control.makefile('rb') as reader:
                spec = _read(reader)
            result = _run_guardian(control, spec)
        except Exception as e:
            result = {'error': str(e) if isinstance(e, BrokerUnavailableError) else type(e).__name__}
        try:
            control.sendall(_encode(result))
        except BrokenPipeError:
            pass


if __name__ == '__main__':
    _guardian_main(int(sys.argv[1]))
