"""Immutable numerical cache transport. Only writers using this protocol may share a root."""

import errno
import os
import shutil
import stat
import tempfile
from pathlib import Path


def namespace_root(path, screen):
    other = "raw_mummer" if screen else "raw_mummer_screen"
    if path.name == "v1" and path.parent.name == other:
        raise ValueError(f"wrong raw cache namespace: {path}")
    return path


def extra_roots(screen=False):
    var = "GPM_LGZ_EXTRA_RAW_MUMMER_SCREEN_CACHE" if screen else "GPM_LGZ_EXTRA_RAW_MUMMER_CACHE"
    paths = [
        Path(p)
        for p in os.environ.get(var, "").split(os.pathsep)
        if p
    ]
    if any(not p.is_absolute() for p in paths):
        raise ValueError("extra raw cache roots must be absolute v1 directory paths")
    return [namespace_root(p, screen) for p in paths]


def regular_entry(path, names):
    """Reject links, devices, FIFOs and incomplete or unexpected inventories before opening."""
    if path.parent.is_symlink() or not stat.S_ISDIR(path.lstat().st_mode):
        return False
    entries = list(path.iterdir())
    return {p.name for p in entries} == {"cache.json", *names} and all(
        stat.S_ISREG(p.lstat().st_mode) for p in entries
    )


def install_new(staged, dest, parent):
    """Atomic no-replace on Linux. Unsupported backends need cooperating directory flocks."""
    import ctypes
    import fcntl

    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is not None:
        if (
            rename(-100, os.fsencode(staged), parent, os.fsencode(dest.name), 1) == 0
        ):  # RENAME_NOREPLACE
            return
        code = ctypes.get_errno()
        if code not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise OSError(code, os.strerror(code), dest)
    fcntl.flock(parent, fcntl.LOCK_EX)
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "immutable destination exists", dest)
    os.rename(staged, dest)


def publish(source, dest, names, verify):
    """Copy (never writable hardlinks), verify, fsync and atomically install or validate winner.

    The brief directory flock serializes only the final name check and rename, including
    the empty/corrupt-destination case where POSIX rename alone would overwrite it.
    A filesystem lacking a working inter-node flock is not a shared-writer backend.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=dest.parent, ignore_cleanup_errors=True) as tmp:
        staged = Path(tmp) / dest.name
        staged.mkdir()
        for name in [*names, "cache.json"]:
            with (source / name).open("rb") as src, (staged / name).open("xb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
                out.flush()
                os.fsync(out.fileno())
        verify(staged)
        fd = os.open(staged, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        parent = os.open(dest.parent, os.O_DIRECTORY)
        try:
            try:
                install_new(staged, dest, parent)
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
            else:
                os.fsync(parent)
                return False
        finally:
            os.close(parent)
        verify(dest)
        return True
