"""Small helpers for the private files of the TUI (history, default-query drop-in; no Textual).

Everything is opened relative to a directory descriptor with ``O_NOFOLLOW``; a directory or file
that is a link, not owned by the user, or open to others is refused (``Unsafe``). A file is
replaced by a temporary file (exclusive, mode 0600) and a rename, so a reader never sees half a
file.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


class Unsafe(Exception):
    """A path that must not be used (a link, a foreign owner, open permissions)."""


def _make_parents(path: Path) -> None:
    """Create ``path`` and its missing ancestors, each with mode 0700 (``makedirs`` would give
    the ancestors the default mode, 0775 under a group-writable umask)."""
    missing: list[Path] = []
    here = path
    while not here.exists() and here != here.parent:
        missing.append(here)
        here = here.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass


def open_dir(path: Path, *, create: bool) -> int:
    """A descriptor of the directory ``path`` (mode 0700 when created here).

    The directory must be owned by the user and not writable by group or others.
    """
    if create:
        _make_parents(path.parent)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise Unsafe(f"cannot open {path}: {os.strerror(exc.errno or 0)}") from None
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or st.st_mode & 0o022:
        os.close(fd)
        raise Unsafe(f"{path} is not owned by you or is writable by others")
    return fd


def read_private(dir_fd: int, name: str, *, cap: int) -> bytes | None:
    """The first ``cap`` bytes of a regular file that is private to the user; else None."""
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dir_fd
        )
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            return None
        return os.read(fd, cap)
    finally:
        os.close(fd)


def replace_private(dir_fd: int, tmp: str, name: str, data: bytes) -> None:
    """Write ``data`` to ``tmp`` (exclusive, no links, mode 0600), then rename it over ``name``.

    ``name`` must not be a link or a non-regular file (``Unsafe``). A stale ``tmp`` is removed
    first. The temporary file never matches ``*.yaml``, so a loader does not take it for a drop-in.
    """
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise Unsafe(f"{name} is not a regular file of yours")
    remove(dir_fd, tmp)
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        remove(dir_fd, tmp)
        raise
    os.fsync(dir_fd)


def remove(dir_fd: int, name: str) -> None:
    """Remove ``name`` (a link is removed, never followed); absent is fine.

    An empty directory at ``name`` is removed too; a full one raises ``OSError`` naming ``name``.
    """
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except (IsADirectoryError, PermissionError) as first:  # Linux: EISDIR; macOS: EPERM
        try:
            os.rmdir(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        except NotADirectoryError:
            raise first from None  # a regular file the OS refused to unlink: say why
