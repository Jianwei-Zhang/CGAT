#!/usr/bin/env python3
"""Standalone client for the per-run CGAT Unix socket. No persisted credentials."""
import json
import select
import shutil
import contextlib
from contextvars import ContextVar
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time


class BrokerUnavailableError(RuntimeError):
    pass


class BrokerProtocolError(BrokerUnavailableError):
    """Explicit negative protocol response from the broker (denied/cancelled/exit_unverified)."""


# Set only in a TelSeeker endpoint worker; the provider reads the same shared
# remaining count used by its target-batch dispatcher, not another CPU ledger.
_round_provider = None


def set_round_provider(provider):
    global _round_provider
    previous, _round_provider = _round_provider, provider
    return previous


def assembly_policy():
    return 'elastic' if os.environ.get('DEGAP_ELASTIC_HIFIASM') == '1' else 'pinned'


def positive(value):
    if type(value) is not int or value < 1:
        raise ValueError(f'Expected a positive integer thread count, got {value!r}')
    return value


def cli_threads(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    return positive(value if value is not None else 20)


def _gap_budget(state):
    total, slots, remaining = map(int, Path(state).read_text().split())
    if positive(slots) > positive(total):
        raise ValueError("more worker slots than total CPUs")
    return total, slots, min(slots, positive(remaining))


# An incremental allowance, not an estimate of the native tool's base RSS.
# Larger than a shard reader (128 MiB) or CIGAR mapper thread (96 MiB).
_EXTRA_THREAD_BYTES = 256 << 20
_assembly_reserve = ContextVar('assembly_reserve', default=0)


@contextlib.contextmanager
def assembly_headroom(reads):
    """Limit CPU lending before read preparation; not a cross-worker lease."""
    if not os.environ.get('DEGAP_GAP_BUDGET') or os.environ.get('CGAT_RESOURCE_BROKER'):
        # The broker gets a peak estimate from the actual prepared inputs.
        yield
        return
    from FindExtensionContigs import hifiasm_peak_bytes
    inputs = [getattr(reads, key, None) for key in ('extensionReads', 'ont_extensionReads')]
    # Native thread selection precedes FASTQ preparation; allow quality bytes.
    reserve = hifiasm_peak_bytes([p for p in inputs if p and os.path.isfile(p)] * 2)
    token = _assembly_reserve.set(reserve)
    try:
        yield
    finally:
        _assembly_reserve.reset(token)


class AssemblyAdmissionError(RuntimeError):
    """A broken or cancelled standalone run must not launch unguarded."""


def _assembly_slots(directory):
    """Under the admission gate, total live peaks and find a reusable file."""
    import fcntl
    reserved = 0
    free = None
    paths = list(directory.iterdir())
    for path in paths:
        with path.open('r+b') as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                reserved += positive(int(probe.read()))
            else:
                free = path
    if free is None:
        names = {path.name for path in paths}
        idx = len(paths)
        while str(idx) in names:
            idx += 1
        free = directory / str(idx)
    return reserved, free


@contextlib.contextmanager
def standalone_assembly(peak_bytes, cpu):
    """Reserve a prepared assembler's peak in the JobExecutor runtime.

    The gate serializes only the check and publication. Each live slot has
    its own exclusive flock; stale contents are ignored and reused. Pass its
    fd to the child and release by close, NOT LOCK_UN: even if the launcher
    dies, a surviving child still owns the same locked open file description.
    """
    runtime = os.environ.get('DEGAP_ASSEMBLY_RUNTIME')
    if not runtime or os.environ.get('CGAT_RESOURCE_BROKER'):
        yield ()
        return

    import fcntl
    from DirectBridge import _available_memory_bytes

    root = Path(runtime)
    slots = root / 'assembly-slots'
    with contextlib.ExitStack() as lease:
        try:
            # Include the same allowance for extra elastic threads as a broker request.
            peak = request('hifiasm', 'standalone', cpu, positive(peak_bytes))['peak_bytes']
            slots.mkdir(mode=0o700, exist_ok=True)
            while True:
                with (root / 'assembly.lock').open('a+b') as gate:
                    fcntl.flock(gate, fcntl.LOCK_EX)
                    if (root / 'cancel').exists():
                        raise AssemblyAdmissionError('Gap jobs cancelled while waiting for assembler RAM')
                    reserved, path = _assembly_slots(slots)

                    # Missing telemetry or an oversized input permits one
                    # isolated launch for progress, never a second one.
                    limit = _available_memory_bytes() * 4 // 5
                    if not reserved or reserved + peak <= limit:
                        slot = lease.enter_context(path.open('a+b'))
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        slot.truncate(0)
                        slot.write(str(peak).encode('ascii'))
                        slot.flush()
                        break
                time.sleep(.1)
        except (OSError, ValueError) as exc:
            raise AssemblyAdmissionError('Cannot reserve standalone assembler RAM') from exc
        yield (slot.fileno(),)


def lone_gap_worker():
    state = os.environ.get('DEGAP_GAP_BUDGET')
    return bool(state and _gap_budget(state)[2] == 1)


# Set only in an isolated side worker. All native stages (including those
# that refresh the elastic budget mid-round) share the same half-grant cap.
_side_limit = ContextVar('side_limit', default=None)


def parallel_side_threads(default):
    """Split one gap's entitlement; never acquire another gap's slot."""
    if positive(default) < 4 or _round_provider is not None:
        return None
    if os.environ.get('DEGAP_ELASTIC_HIFIASM', '1') != '1':  # explicit native pin
        return None
    state = os.environ.get('DEGAP_GAP_BUDGET')
    threshold = 8
    if state:
        _, slots, active = _gap_budget(state)
        if active == slots and slots > 1:
            threshold = 12  # keep small saturated workers serial
    grant = round_threads(default)
    return grant // 2 if grant >= threshold else None


@contextlib.contextmanager
def side_budget(limit, runtime):
    # A standalone GapFiller has no JobExecutor. Both children must use
    # the SAME admission gate; never replace an existing run-wide gate.
    previous = os.environ.get('DEGAP_ASSEMBLY_RUNTIME')
    install = not os.environ.get('CGAT_RESOURCE_BROKER') and not previous
    token = _side_limit.set(positive(limit))
    try:
        if install:
            os.environ['DEGAP_ASSEMBLY_RUNTIME'] = runtime
        yield
    finally:
        _side_limit.reset(token)
        if install:
            if previous is None:
                os.environ.pop('DEGAP_ASSEMBLY_RUNTIME', None)
            else:
                os.environ['DEGAP_ASSEMBLY_RUNTIME'] = previous


def round_threads(default):
    """The parent publishes only decreasing counts, including queued gaps."""
    positive(default)
    if _round_provider is not None:
        return positive(_round_provider(default))
    state = os.environ.get("DEGAP_GAP_BUDGET")
    limit = _side_limit.get()
    if not state:
        return min(default, limit) if limit else default
    total, slots, active = _gap_budget(state)
    base, desired = total // slots, total // active
    if limit:
        desired = min(limit, max(1, desired // 2))
        base = min(desired, max(1, base // 2))
    if desired == base:
        return base
    # Split at most half of available host/cgroup headroom among survivors.
    # Missing telemetry disables lending, not the original allocation. A broker
    # can still grant fewer CPUs or queue the entire stage on its peak request.
    from DirectBridge import _available_memory_bytes
    share = _available_memory_bytes() // active // (2 if limit else 1)
    extra = max(0, share - _assembly_reserve.get()) // (2 * _EXTRA_THREAD_BYTES)
    return min(desired, base + extra)


def request(stage, attempt, cpu, peak_bytes=256 << 20):
    state = os.environ.get('DEGAP_GAP_BUDGET')
    if state and stage in ('minimap2', 'overlap-mapping', 'hifiasm'):
        total, slots, _ = _gap_budget(state)
        base = max(1, total // slots // 2) if _side_limit.get() else (total // slots)
        peak_bytes += max(0, positive(cpu) - base) * _EXTRA_THREAD_BYTES
    label = str(attempt)
    if len(label) > 512:
        import hashlib
        label = label[:430] + ':' + hashlib.sha256(os.fsencode(label)).hexdigest()
    return dict(stage=stage, attempt=label, min_cpu=1, desired_cpu=positive(cpu),
                peak_bytes=peak_bytes, scratch_bytes=0, io_class="cpu_mem",
                retry_class="non_evictable")


class BrokerClient:
    def __init__(self, path, token, scope):
        self.path, self.token, self.scope = path, token, scope

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        path = env.get("CGAT_RESOURCE_BROKER", "")
        if not path:
            return None
        if not os.path.isabs(path) or not env.get("CGAT_RESOURCE_TOKEN") or not env.get("CGAT_RESOURCE_SCOPE"):
            raise BrokerUnavailableError("Incomplete resource broker configuration")
        return cls(path, env["CGAT_RESOURCE_TOKEN"], env["CGAT_RESOURCE_SCOPE"])

    def _rpc(self, op, **fields):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(10)
                sock.connect(self.path)
                sock.sendall(json.dumps(dict(fields, op=op, token=self.token)).encode() + b"\n")
                with sock.makefile("rb") as stream:
                    line = stream.readline(65537)
                if len(line) > 65536 or not line.endswith(b"\n"):
                    raise ValueError("incomplete response")
                response = json.loads(line)
                if not isinstance(response, dict) or "status" not in response:
                    raise ValueError("invalid response")
                return response
        except (ValueError, OSError) as exc:
            raise BrokerUnavailableError(f"Resource broker {op} failed") from exc

    def _ok(self, op, **fields):
        response = self._rpc(op, **fields)
        if response["status"] != "ok":
            reason = response.get("reason", response["status"])
            raise BrokerProtocolError(f"Resource broker refused {op}: {reason}")
        return response

    def prepare(self, req_dict, *, timeout_seconds=None, poll_interval=0.25, wait=time.sleep):
        """Negotiate a guarded preparation ticket if supported by the broker; returns prep_id or None."""
        if positive(req_dict["min_cpu"]) > positive(req_dict["desired_cpu"]):
            raise ValueError("minimum CPUs exceed desired CPUs")
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        while True:
            result = self._rpc("prepare", **dict(req_dict, scope=self.scope, wait_seconds=0.0))
            status = result["status"]
            if status == "ready":
                prep_id = result.get("prep_id")
                if not isinstance(prep_id, str) or not prep_id:
                    raise BrokerProtocolError("Invalid resource preparation response")
                return prep_id
            if status == "queued":
                retry = result.get("retry_after", poll_interval)
                if not isinstance(retry, (int, float)) or retry < 0:
                    raise BrokerUnavailableError("Invalid resource queue response")
                delay = max(0.01, min(5.0, retry))
                if deadline is not None:
                    if time.monotonic() >= deadline:
                        raise BrokerUnavailableError("Resource prepare wait timed out")
                    delay = min(delay, max(0, deadline - time.monotonic()))
                wait(delay)
                continue
            reason = result.get("reason", "")
            if status == "ok" or reason in ("unknown_op", "unknown op", "unsupported_op"):
                return None
            raise BrokerProtocolError(f"Resource prepare {status}: {reason or 'unknown'}")

    def release_prepare(self, prep_id):
        self._ok("release_prepare", prep_id=prep_id)

    def acquire(self, req_dict, *, timeout_seconds=None, poll_interval=0.25, wait=time.sleep,
                ready_group=None, prep_id=None):
        if positive(req_dict["min_cpu"]) > positive(req_dict["desired_cpu"]):
            raise ValueError("minimum CPUs exceed desired CPUs")
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        fields = dict(req_dict, scope=self.scope, wait_seconds=0.0)
        if ready_group is not None:
            fields["ready_group"] = dict(ready_group)
        if prep_id is not None:
            fields["prep_id"] = prep_id
        while True:
            result = self._rpc("request", **fields)
            if result["status"] == "grant":
                if (not isinstance(result.get("lease_id"), str) or not result["lease_id"] or
                        type(result.get("cpu")) is not int or type(result.get("peak_bytes")) is not int or
                        not req_dict["min_cpu"] <= result["cpu"] <= req_dict["desired_cpu"] or
                        result.get("peak_bytes", -1) < req_dict["peak_bytes"]):
                    raise BrokerUnavailableError("Invalid resource grant")
                return result
            if result["status"] != "queued":
                raise BrokerProtocolError(f"Resource request {result['status']}: {result.get('reason', 'unknown')}")
            retry = result.get("retry_after", poll_interval)
            if not isinstance(retry, (int, float)) or retry < 0:
                raise BrokerUnavailableError("Invalid resource queue response")
            delay = max(0.01, min(5.0, retry))
            if deadline is not None:
                if time.monotonic() >= deadline:
                    raise BrokerUnavailableError("Resource grant wait timed out")
                delay = min(delay, max(0, deadline-time.monotonic()))
            wait(delay)

    def started(self, lease_id, *, pid, pgid, start_ticks=None, guarded=False):
        self._ok("started", lease_id=lease_id, pid=pid, pgid=pgid, start_ticks=start_ticks,
                 **({"guarded": True} if guarded else {}))

    def finished(self, lease_id, *, status="ok", observed_peak_bytes=None):
        self._ok("finished", lease_id=lease_id, exit_status=status, observed_peak_bytes=observed_peak_bytes)

    def status(self):
        return self._ok("status")

    def cancel(self):
        return self._ok("cancel", scope=self.scope)

    def run_supervised(self, argv, *, req_dict, env=None, cwd=None, stdout=None, stderr=None, timeout=None):
        """Gate exec until PID registration. argv may bind native flags to granted CPUs."""
        if stdout == subprocess.PIPE or stderr == subprocess.PIPE:
            raise ValueError('PIPE is unsupported; supply a file or DEVNULL')
        req = dict(req_dict)
        desired = positive(req['desired_cpu'])
        if positive(req['min_cpu']) > desired:
            raise ValueError('minimum CPUs exceed desired CPUs')
        fixed = not callable(argv)
        if fixed:
            req['min_cpu'] = desired
        child_env = dict(os.environ if env is None else env)
        if cwd is not None and not Path(cwd).is_dir():
            raise FileNotFoundError(cwd)
        def bind(cpu):
            args = argv if fixed else argv(cpu)
            if not isinstance(args, (list, tuple)) or not args:
                raise ValueError('nonempty argv required')
            args = [os.fsdecode(x) for x in args]
            if any('\0' in x for x in args):
                raise ValueError('invalid native argument')
            exe = args[0]
            if '/' in exe:
                exe = os.path.abspath(os.path.join(cwd or '.', exe))
            exe = shutil.which(exe, path=child_env.get('PATH', os.defpath))
            if not exe:
                raise FileNotFoundError(args[0])
            return [exe, *args[1:]]
        # Fixed argv must be valid before reservation. Elastic binders execute
        # only once, at the granted count and after establishing cleanup ownership.
        initial = bind(desired) if fixed else None
        ctl, peer = socket.socketpair()
        with ctl, peer, contextlib.ExitStack() as pins:
            proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), 'guardian', str(peer.fileno())],
                env=child_env, cwd=cwd, stdout=stdout, stderr=stderr, pass_fds=(peer.fileno(),), start_new_session=True)
            peer.close()
            guardian_fd = _pin(proc.pid, pins)
            prep_id = None
            prep_consumed = False
            try:
                if sys.platform.startswith('linux'):
                    prep_id = self.prepare(req)
                with ctl.makefile('rb') as stream:
                    _send(ctl, dict(path=self.path, token=self.token, scope=self.scope, req=req,
                                    timeout=timeout, caller=os.getpid(), prep_id=prep_id))
                    ready = _reply(stream)
                    prep_consumed = True
                    grant, leader = ready['grant'], ready['leader']
                    leader_fd = _pin(leader, pins, ready['ticks'])
                    cpu = grant['cpu']
                    command = initial if fixed else bind(cpu)
                    _send(ctl, command)
                    print(f"[grant] stage={req['stage']} attempt={req['attempt']} threads={cpu} "
                          f"lease={grant['lease_id']} peak_bytes={grant['peak_bytes']}", flush=True)
                    if not self._await_guardian(ctl, grant['lease_id'], timeout):
                        # Wake a stopped protocol owner. Its direct, unreaped child
                        # pins the native PGID; never signal a guessed native PID.
                        _wake(proc, guardian_fd)
                        if not select.select([ctl], [], [], 2)[0]:
                            _stop_verified_group(leader, leader_fd, ready['ticks'])
                            if not select.select([ctl], [], [], 12)[0]:
                                raise BrokerUnavailableError('Unresolved native drain; no completion proof')
                    outcome = _reply(stream)
                    return outcome['code'], dict(grant, argv=command)
            finally:
                ctl.close()  # EOF cancels queued or running work even on caller SIGKILL.
                _wake(proc, guardian_fd)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired as exc:
                    raise BrokerUnavailableError('Unresolved guardian drain; reservation retained') from exc
                finally:
                    if prep_id is not None and not prep_consumed:
                        try:
                            self.release_prepare(prep_id)
                        except BrokerUnavailableError:
                            pass

    def _await_guardian(self, ctl, lease, timeout):
        """True for a readable reply/EOF; False when custody recovery is needed."""
        if timeout is not None:
            return bool(select.select([ctl], [], [], timeout + 1)[0])
        # A stopped guardian cannot observe its own cancellation. Status may
        # also say cancelled for a finished lease: only the reply proves exit.
        while not select.select([ctl], [], [], 1)[0]:
            try:
                state = self._ok('status', lease_id=lease)
            except BrokerUnavailableError:
                # Revoke our launch even if the broker subsequently recovers.
                ctl.shutdown(socket.SHUT_WR)
                return False
            if state.get('cancelled') or state.get('draining'):
                return False
        return True


def _pin(pid, stack, ticks=None):
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        return None
    fd = os.pidfd_open(pid)
    stack.callback(os.close, fd)
    if ticks is not None and _epoch_group(pid) != (ticks, pid):
        raise BrokerUnavailableError('Native session identity changed')
    return fd


def _epoch_group(pid):
    row = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return row[19], int(row[2])


def _wake(proc, fd):
    try:
        if fd is not None:
            signal.pidfd_send_signal(fd, signal.SIGCONT)
        elif proc.poll() is None and signal.getsignal(signal.SIGCHLD) != signal.SIG_IGN:
            os.kill(proc.pid, signal.SIGCONT)
    except ProcessLookupError:
        pass


def _stop_verified_group(pid, fd, ticks):
    # Independent timeout backstop. Only the protocol owner may reap/refund.
    # Never killpg on the strength of a check followed by a numeric PID lookup.
    if fd is None:
        raise BrokerUnavailableError('Unresolved guardian: no pinned group identity')
    import errno
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL, None, 4)  # PIDFD_SIGNAL_PROCESS_GROUP
        return
    except ProcessLookupError:
        return
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
    # Older kernel: pin and revalidate each member before signalling it.
    for path in Path('/proc').iterdir():
        if not path.name.isdecimal():
            continue
        member = int(path.name)
        try:
            if _epoch_group(member)[1] == pid:
                with contextlib.ExitStack() as pins:
                    handle = _pin(member, pins)
                    if _epoch_group(member)[1] == pid and _epoch_group(pid) == (ticks,pid):
                        signal.pidfd_send_signal(handle, signal.SIGKILL)
        except (ProcessLookupError, FileNotFoundError):
            continue


def _send(sock, data):
    sock.sendall(json.dumps(data).encode() + b'\n')


def _reply(stream):
    line = stream.readline()
    if not line:
        raise BrokerUnavailableError('Guardian disconnected without exit proof')
    data = json.loads(line)
    if 'timeout' in data:
        raise subprocess.TimeoutExpired('native stage', data['timeout'])
    if 'error' in data:
        raise BrokerUnavailableError(data['error'])
    return data


def _subreaper():
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if sys.platform.startswith('linux'):
        import ctypes
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), 'cannot supervise descendants')


def _children():
    candidates = [Path('/proc/thread-self/children')]
    if hasattr(os, 'gettid'):
        candidates.append(Path(f'/proc/self/task/{os.gettid()}/children'))
    for path in candidates:
        try:
            return [int(tok) for tok in path.read_text().split()]
        except OSError:
            continue
    # Fallback: scan /proc/<pid>/stat for direct children (including subreaper-adopted descendants)
    # whose PPID equals our PID. Raise if /proc itself is unreadable (unknown != empty).
    me = os.getpid()
    found = []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            row = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
            if int(row[1]) == me:
                found.append(int(entry.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError, ValueError):
            continue
    return found


def _drain(proc, *, grace=0):
    # Sole waiter, SIGCHLD=DFL. The group's leader is still our child (possibly
    # zombie); the kernel cannot recycle its PID before our explicit wait.
    if proc.returncode is not None:
        raise BrokerUnavailableError('Lost group ownership')
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    code = proc.wait(timeout=4)
    gentle = time.monotonic() + grace
    end = gentle + 4
    while True:
        if sys.platform.startswith('linux'):
            for pid in _children():
                try:
                    if time.monotonic() >= gentle or os.getpgid(pid) == proc.pid:
                        os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, os.WNOHANG)
                except (ChildProcessError, ProcessLookupError):
                    pass
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            if not sys.platform.startswith('linux') or not _children():
                return code
        if time.monotonic() >= end:
            raise BrokerUnavailableError('Unresolved native process group')
        time.sleep(.02)


@contextlib.contextmanager
def _exit_probe(pid):
    if hasattr(os, 'waitid') and hasattr(os, 'WNOWAIT'):
        yield lambda: os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    else:  # Register before releasing the exec gate.
        with select.kqueue() as kq:
            kq.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD)], 0, 0)
            yield lambda: kq.control([], 1, 0)


def _guardian(control, stream, spec):
    _subreaper()
    client = BrokerClient(spec['path'], spec['token'], spec['scope'])
    req = spec['req']
    # Construct the entire fallible supervision tree BEFORE the reservation.
    # The permanent protocol owner requests directly, avoiding a window in
    # which the requester dies between grant and ownership transfer.
    gate, reader = socket.socketpair()
    with gate, reader:
        proc = subprocess.Popen([sys.executable, __file__, 'exec', str(reader.fileno())],
                                pass_fds=(reader.fileno(),), start_new_session=True)
        reader.close()
        lease = None
        outcome = 'error'
        try:
            with _exit_probe(proc.pid) as probe:
                def wait_for_admission(delay):
                    if os.getppid() != spec['caller'] or select.select([control], [], [], delay)[0]:
                        raise BrokerUnavailableError('Requester disconnected before admission')
                wait_for_admission(0)
                ticks = Path(f'/proc/{proc.pid}/stat').read_text().rsplit(')',1)[1].split()[19] if sys.platform.startswith('linux') else None
                prep_id = spec.get('prep_id')
                guarded = bool(prep_id and sys.platform.startswith('linux') and ticks)
                if guarded:
                    grant = client.acquire(
                        req,
                        wait=wait_for_admission,
                        ready_group=dict(pid=proc.pid, pgid=proc.pid, start_ticks=ticks),
                        prep_id=prep_id,
                    )
                else:
                    grant = client.acquire(req, wait=wait_for_admission)
                lease = grant['lease_id']
                client.started(lease, pid=proc.pid, pgid=proc.pid, start_ticks=ticks, guarded=guarded)
                _send(control, dict(grant=grant, leader=proc.pid, ticks=ticks))
                end = time.monotonic() + 10
                while not select.select([control], [], [], .1)[0]:
                    if os.getppid() != spec['caller'] or time.monotonic() >= end:
                        raise BrokerUnavailableError('Requester lost before launch')
                args = json.loads(stream.readline())  # EOF cannot open the gate.
                state = client._ok('status', lease_id=lease)
                if state.get('cancelled') or state.get('draining') or os.getppid() != spec['caller']:
                    raise BrokerUnavailableError('Launch no longer admitted')
                _send(gate, [args, grant['cpu']])
                gate.close()
                timeout = spec['timeout']
                start = last_poll = time.monotonic()
                exited = failed = False
                while True:
                    now = time.monotonic()
                    if os.getppid() != spec['caller'] or select.select([control], [], [], .03)[0]:
                        raise BrokerUnavailableError('Requester disconnected')
                    if timeout is not None and now-start >= timeout:
                        raise subprocess.TimeoutExpired('native stage',timeout)
                    exited = exited or probe()
                    if exited:
                        if not sys.platform.startswith('linux'):
                            table = subprocess.check_output(['/bin/ps','-axo','pid=,pgid='],timeout=3)
                            if not any(int(p)!=proc.pid and int(g)==proc.pid for p,g in
                                       (line.split() for line in table.splitlines())):
                                break
                            continue
                        others = [p for p in _children() if p != proc.pid] if sys.platform.startswith('linux') else []
                        if not others or getattr(exited, 'si_status', 0):
                            break
                        for p in others:
                            _, status = os.waitpid(p, os.WNOHANG)
                            failed |= bool(status)
                    if now-last_poll >= 1.0:
                        state = client._ok('status', lease_id=lease)
                        if state.get('cancelled') or state.get('draining'):
                            raise BrokerProtocolError('Resource broker cancelled native stage')
                        last_poll = now
                state = client._ok('status', lease_id=lease)
                if state.get('cancelled') or state.get('draining'):
                    raise BrokerProtocolError('Resource broker cancelled native stage')
                outcome = 'completed'
        finally:
            primary = sys.exc_info()[1]
            code = None
            try:
                code = _drain(proc)
            finally:
                if lease is not None:
                    ok_exit = outcome == 'completed' and code == 0 and not failed
                    try:
                        client.finished(lease, status='ok' if ok_exit else 'error')
                    except BrokerProtocolError:
                        if primary is None:
                            raise
                        sys.stderr.write(
                            f"[warning] Resource broker refused finished() during cleanup of lease {lease}\n"
                        )
                    except BrokerUnavailableError as exc:
                        if ok_exit or primary is not None:
                            sys.stderr.write(
                                f"[warning] Resource broker finished() transport ack failed for lease {lease}: {exc}\n"
                            )
                        else:
                            raise
        return dict(code=code or int(failed))


# Coordinator-owned job slots. The protocol owner above cannot be reused as
# the Python hook itself must run in an inherited (not exec'd) fork context.
class _ForkChild:
    def __init__(self, pid):
        self.pid, self.returncode = pid, None

    def wait(self, timeout):
        end = time.monotonic()+timeout
        while True:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.returncode = os.waitstatus_to_exitcode(status)
                return self.returncode
            if time.monotonic() >= end:
                raise BrokerUnavailableError('Job worker did not drain')
            time.sleep(.01)


def _flush_stdio():
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except (OSError, ValueError):
                pass


def _owned_job(parent, cancel, result, proof, fn, args):
    import pickle
    _subreaper()
    terminated = [False]

    def _on_stop(_signum, _frame):
        terminated[0] = True

    prev_sig = {sig: signal.signal(sig, _on_stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    if terminated[0]:
        cancel.touch()
        raise RuntimeError('Job guardian interrupted before launch')
    ready, writer = os.pipe()
    go, authorize = os.pipe()
    _flush_stdio()
    pid = os.fork()
    if not pid:
        try:
            for sig, handler in prev_sig.items():
                signal.signal(sig, handler)
            os.close(ready)
            os.setsid()
            os.close(authorize)
            os.write(writer, b'1'); os.close(writer)
            if os.read(go,1) != b'1' or cancel.exists():
                os._exit(125)
            os.close(go)
            try:
                value = ('ok', fn(*args))
            except Exception as exc:
                value = ('exception', exc)
            try:
                payload = pickle.dumps(value)
                if value[0] == 'exception':
                    pickle.loads(payload)
            except Exception:
                if value[0] == 'exception':
                    exc = value[1]
                    payload = pickle.dumps(('exception', RuntimeError(f'{type(exc).__name__}: {exc}')))
                else:
                    raise
            result.write(payload); result.flush()
            _flush_stdio()
            os._exit(0)
        except BaseException:
            _flush_stdio()
            os._exit(125)
    os.close(writer); os.close(go)
    try:
        with _exit_probe(pid) as probe:
            while not select.select([ready], [], [], .05)[0]:
                if terminated[0] or cancel.exists() or os.getppid() != parent or probe():
                    raise RuntimeError('Lost worker before session setup')
            if os.read(ready, 1) != b'1':
                raise RuntimeError('Lost worker before session setup')
            if sys.platform.startswith('linux'):
                identity = cancel.parent/f'group-{os.getpid()}'
                pending = identity.with_suffix('.pending')
                pending.write_text(json.dumps([pid,_epoch_group(pid)[0]])); os.replace(pending,identity)
            proof[0] = pid
            os.write(authorize,b'1')
            while True:
                exited = probe()
                if exited:
                    if getattr(exited, "si_status", 0):
                        cancel.touch()  # no new admissions while draining a broken group
                    break
                if terminated[0] or cancel.exists() or os.getppid() != parent:
                    break
                time.sleep(.02)
    finally:
        os.close(ready); os.close(authorize)
        code = _drain(_ForkChild(pid), grace=4)
        proof[1] = 1
    if code or terminated[0]:
        cancel.touch()
        raise RuntimeError(f'Job worker exited abruptly: {code}')


@contextlib.contextmanager
def job_runtime(prefix):
    import tempfile
    root = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield str(root)
    finally:
        # Preserve the budget/diagnostics, never recycle capacity on uncertain exit.
        if not (root/'unresolved').exists():
            shutil.rmtree(root)


class OwnedJobs:
    """Dispatch only from the coordinator; a slot returns after tree drain."""
    def __init__(self, slots, directory):
        import multiprocessing
        self.ctx = multiprocessing.get_context('fork')
        self.slots = positive(slots)
        self.cancel = Path(directory)/'cancel'
        self.pending, self.active = {}, {}

    def __enter__(self):
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            raise RuntimeError("Job coordinator requires observable child exit status")
        return self

    def submit(self, fn, *args):
        from concurrent.futures import Future
        future = Future()
        self.pending[future] = fn, args
        return future

    def next_done(self):
        import pickle
        import tempfile
        while True:
            finished = [(f,p,buf) for f,(p,buf,proof) in self.active.items() if p.exitcode is not None]
            if self.cancel.exists() or any(p.exitcode or not self.active[f][2][1] for f,p,_ in finished):
                raise RuntimeError('Broken worker pool; stopping admission and draining jobs')
            if finished:
                future, proc, buf = finished[0]
                del self.active[future]
                proc.join(); proc.close()
                with buf:
                    buf.seek(0)
                    tag, value = pickle.load(buf)
                if tag == 'ok':
                    future.set_result(value)
                else:
                    future.set_exception(value)
                return future
            while self.pending and len(self.active) < self.slots:
                f = next(iter(self.pending))
                fn,args = self.pending.pop(f)
                # Anonymous inherited fd: no recovery pickle on disk/by path.
                buf = tempfile.TemporaryFile()
                proof = self.ctx.RawArray("q", 2)
                _flush_stdio()
                p = self.ctx.Process(target=_owned_job, args=(os.getpid(),self.cancel,buf,proof,fn,args))
                p.start()
                self.active[f] = p, buf, proof
            time.sleep(.02)

    def __exit__(self, *exc):
        self.cancel.touch()
        unresolved = []
        for p,buf,proof in self.active.values():
            p.join(timeout=12)
            if p.is_alive() or not proof[1]:
                # Guardian loss is not proof of exit. Kill only the recorded
                # session/epoch and preserve the run for reconciliation.
                unresolved.append((p.pid,proof[0]))
                (self.cancel.parent/'unresolved').write_text(json.dumps(unresolved))
                identity = self.cancel.parent/f'group-{p.pid}'
                if identity.exists() and sys.platform.startswith('linux'):
                    pid,ticks = json.loads(identity.read_text())
                    try:
                        with contextlib.ExitStack() as pins:
                            _stop_verified_group(pid, _pin(pid,pins,ticks), ticks)
                    except (ProcessLookupError,FileNotFoundError):
                        pass
            if not p.is_alive():
                p.close()
            buf.close()
        if unresolved:
            marker = self.cancel.parent/'unresolved'
            marker.write_text(json.dumps(unresolved))
            raise RuntimeError(f'Lost job drain proof; retained runtime: {marker.parent}')


def _junction_mapper(args):
    """Executable adapter for BoundaryVerifier's Popen screen and exact runs.

    Keep logical -t in the verifier's command/receipt. Bind the real mapper
    only at launch; never send grant messages into the streaming PAF pipe.
    """
    with contextlib.redirect_stdout(sys.stderr):
        if '-t' not in args:
            raise ValueError('junction mapper requires -t <threads>')
        index = args.index('-t') + 1
        if index >= len(args) or len(args) < 3:
            raise ValueError('malformed junction mapper arguments')
        desired = round_threads(cli_threads(args[index]))
        tool = shutil.which('minimap2')
        if not tool:
            raise FileNotFoundError('minimap2')

        def command(cpu):
            return [tool, *args[:index], str(cpu), *args[index+1:]]

        client = BrokerClient.from_env()
        if client is None:
            if hasattr(signal, 'SIGPIPE'):
                signal.signal(signal.SIGPIPE, signal.SIG_DFL)
            os.execv(tool, command(desired))
        from DirectBridge import _estimate_minimap2_peak_bytes
        target, queries = args[-2:]
        peak = _estimate_minimap2_peak_bytes(target, queries, desired, extra_args=args[:-2])
        terminated = []

        def _on_signal(signum, _frame):
            if not terminated:
                terminated.append(signum)
                raise SystemExit(128 + signum)

        prev = {sig: signal.signal(sig, _on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            code, _ = client.run_supervised(command, req_dict=request('junction-mapping', target, desired, peak))
        finally:
            for sig, handler in prev.items():
                signal.signal(sig, handler)
        return (128 - code) if code < 0 else code


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '-x':
        sys.exit(_junction_mapper(sys.argv[1:]))
    with socket.socket(fileno=int(sys.argv[2])) as channel, channel.makefile('rb') as stream:
        if sys.argv[1] == 'exec':
            args, cpu = json.loads(stream.readline())
            channel.close(); stream.close()
            if os.path.basename(args[0]) == 'hifiasm':
                import resource
                _, hard = resource.getrlimit(resource.RLIMIT_CPU)
                limit = 7200 if hard == resource.RLIM_INFINITY else min(hard,7200)
                resource.setrlimit(resource.RLIMIT_CPU,(limit,limit))
            os.execvpe(args[0], args, dict(os.environ, OMP_NUM_THREADS=str(cpu)))
        else:
            try:
                reply = _guardian(channel, stream, json.loads(stream.readline()))
            except subprocess.TimeoutExpired as exc:
                reply = dict(timeout=exc.timeout)
            except Exception as exc:
                reply = dict(error=str(exc))
            try:
                _send(channel, reply)
            except BrokenPipeError:
                pass
