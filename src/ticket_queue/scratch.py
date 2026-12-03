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
``O_NOFOLLOW``, checked to be ours) gets owner access (0700) restored with ``fchmod`` on the open
descriptor, so a read-only tree can be emptied (what ``rerank.runner`` does for its own run
directory). Only a directory that cannot be opened for lack of permission is ``chmod``-ed by name,
after an ``lstat`` proving it a directory of ours; a link is never followed or ``chmod``-ed. The
walk is iterative (a tree deeper than 256 levels is a note). Any ``Exception`` while removing one
directory is a note for it and the sweep goes on; a signal's ``BaseException`` propagates.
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
_MAX_DEPTH = 256  # open descriptors held while emptying; far below the usual 1024 limit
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


def _open_dir(parent: int, name: str, seen: os.stat_result) -> int:
    """Open the subdirectory ``name`` of ``parent`` (``seen`` is its ``lstat``) and return the fd.

    Opened with ``O_NOFOLLOW | O_DIRECTORY``, then it must be the same inode and ours; owner
    access is restored with ``fchmod`` on the open descriptor. Only when the open is refused for
    lack of permission is the mode changed by name, after an ``lstat`` that proves a directory of
    ours; any failure there is an ``OSError``. A link is never followed or chmod-ed.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except OSError as exc:
        if exc.errno != errno.EACCES:
            raise
        again = os.lstat(name, dir_fd=parent)
        if (
            not stat.S_ISDIR(again.st_mode)
            or again.st_uid != _my_uid()
            or (again.st_dev, again.st_ino) != (seen.st_dev, seen.st_ino)
        ):
            raise
        try:
            os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
        except (ValueError, NotImplementedError, OSError) as chmod_exc:
            raise PermissionError(
                errno.EACCES, f"cannot restore owner access: {chmod_exc}"
            ) from chmod_exc
        fd = os.open(name, flags, dir_fd=parent)
    try:
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != (seen.st_dev, seen.st_ino):
            raise OSError(errno.ESTALE, "Stale file handle")
        if not stat.S_ISDIR(held.st_mode) or held.st_uid != _my_uid():
            raise PermissionError(errno.EPERM, "Operation not permitted")
        if stat.S_IMODE(held.st_mode) & 0o700 != 0o700:
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _empty(fd: int) -> None:
    """Remove everything inside the open directory ``fd`` (ours, not followed), restoring 0700.

    Iterative, with one open descriptor per level of depth; a tree deeper than ``_MAX_DEPTH`` is
    an ``OSError`` (a note), never a ``RecursionError``. Descriptors opened here are closed on
    every exit.
    """
    os.fchmod(fd, 0o700)
    # frames: (descriptor, remaining entries, name in the parent); the root fd belongs to the caller
    stack: list[tuple[int, Iterator[str], str]] = [(fd, iter(os.listdir(fd)), "")]
    try:
        while stack:
            top, entries, _ = stack[-1]
            entry = next(entries, None)
            if entry is None:
                _, _, name = stack.pop()
                if stack:
                    os.close(top)
                    os.rmdir(name, dir_fd=stack[-1][0])
                continue
            seen = os.lstat(entry, dir_fd=top)
            if not stat.S_ISDIR(seen.st_mode):
                os.unlink(entry, dir_fd=top)
                continue
            if len(stack) >= _MAX_DEPTH:
                raise OSError(errno.ELOOP, "Directory tree too deep")
            child = _open_dir(top, entry, seen)
            try:
                stack.append((child, iter(os.listdir(child)), entry))
            except BaseException:
                os.close(child)
                raise
    finally:
        for open_fd, _, _ in stack[1:]:
            os.close(open_fd)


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
                except Exception as exc:  # BaseException (a signal) still propagates
                    reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
                    notes.append(f"could not remove the scratch directory {name}: {reason}")
            finally:
                os.close(fd)
    finally:
        os.close(root_fd)
    return total, notes
