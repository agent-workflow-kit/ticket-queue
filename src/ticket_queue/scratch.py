"""Scratch directories of probes and custom re-rank commands (issue #103; design D-32).

``validate --probe`` makes ``tq-probe-*`` and a custom re-rank command's run ``tq-rerank-*`` with
``tempfile.mkdtemp`` in the temporary directory. A SIGKILL leaves them behind. ``hold`` makes the
owner visible: the running process holds an exclusive ``flock`` on the directory itself for its
whole life (released by the kernel when it dies, so a reused pid cannot fool it). ``sweep`` removes
a directory only when all of these hold:

1. it sits directly in ``tempfile.gettempdir()`` and its name is exactly ``tq-probe-`` or
   ``tq-rerank-`` plus the eight characters ``mkdtemp`` draws (``[a-z0-9_]``);
2. ``lstat`` (no link followed) says it is a directory, and it is opened with ``O_NOFOLLOW`` and is
   still the same inode;
3. it is owned by the current user;
4. its modification time is more than ``STALE_AFTER`` before ``now`` (this also covers the moment
   between ``mkdtemp`` and ``hold``, and a run of an older version that took no lock);
5. no process holds its lock (taken with ``LOCK_NB``, kept while removing).

Removal is descriptor based (``_empty``, relative to the locked directory): links inside are
unlinked, never followed. A directory reached that way from the locked one (opened with
``O_NOFOLLOW``, checked to be ours) gets owner access (0700) restored, relative to its parent
descriptor and without following links, so a read-only tree can be emptied (what
``rerank.runner`` does for its own run directory); nothing else is ever ``chmod``-ed. A failure is
a note, never an exception.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

STALE_AFTER = timedelta(hours=24)
_NAME = re.compile(r"tq-(?:probe|rerank)-[a-z0-9_]{8}")


def _my_uid() -> int:
    return os.getuid()


@contextmanager
def hold(path: str) -> Iterator[None]:
    """Hold an exclusive lock on the directory ``path`` while the block runs (best effort)."""
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        pass  # unlocked: the age rule alone protects the directory
    try:
        yield
    finally:
        if fd >= 0:
            os.close(fd)


def _lock(root_fd: int, name: str, seen: os.stat_result, notes: list[str]) -> int | None:
    """The open, locked directory, or None when it is not the same, or in use.

    A directory that exists but cannot be opened for lack of permission is a note, not a skip.
    """
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=root_fd,
        )
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            notes.append(f"could not remove the scratch directory {name}: {exc.strerror}")
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != (seen.st_dev, seen.st_ino):
            raise OSError("replaced")
    except OSError:
        os.close(fd)
        return None
    return fd


def _empty(fd: int) -> None:
    """Remove everything inside the open directory ``fd`` (ours, not followed), restoring 0700.

    Every subdirectory gets owner access back relative to its parent without following links, is
    then opened with ``O_NOFOLLOW`` and must be the same directory and ours.
    """
    os.fchmod(fd, 0o700)
    for entry in os.listdir(fd):
        seen = os.lstat(entry, dir_fd=fd)
        if not stat.S_ISDIR(seen.st_mode):
            os.unlink(entry, dir_fd=fd)
            continue
        # not following: a link swapped in after the lstat is refused, never chmod-ed
        os.chmod(entry, 0o700, dir_fd=fd, follow_symlinks=False)
        child = os.open(
            entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
        )
        try:
            held = os.fstat(child)
            if (held.st_dev, held.st_ino) != (seen.st_dev, seen.st_ino):
                raise OSError(errno.ESTALE, "Stale file handle")
            if held.st_uid != _my_uid():
                raise PermissionError(errno.EPERM, "Operation not permitted")
            _empty(child)
        finally:
            os.close(child)
        os.rmdir(entry, dir_fd=fd)


def sweep(
    now: datetime, *, dry_run: bool = False, root: str | None = None
) -> tuple[int, list[str]]:
    """Remove the stale scratch directories; ``(directories, notes)``. Never raises."""
    notes: list[str] = []
    try:
        base = tempfile.gettempdir() if root is None else root
        root_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return 0, notes
    cutoff = (now - STALE_AFTER).timestamp()
    total = 0
    try:
        try:
            names = sorted(os.listdir(root_fd))
        except OSError:
            return 0, notes
        for name in names:
            if _NAME.fullmatch(name) is None:
                continue
            try:
                seen = os.lstat(name, dir_fd=root_fd)
            except OSError:
                continue
            if not stat.S_ISDIR(seen.st_mode) or seen.st_uid != _my_uid():
                continue
            if seen.st_mtime >= cutoff:
                continue
            fd = _lock(root_fd, name, seen, notes)
            if fd is None:
                continue
            try:
                if dry_run:
                    total += 1
                    continue
                try:
                    _empty(fd)
                    os.rmdir(name, dir_fd=root_fd)
                    total += 1
                except OSError as exc:
                    notes.append(f"could not remove the scratch directory {name}: {exc.strerror}")
            finally:
                os.close(fd)
    finally:
        os.close(root_fd)
    return total, notes
