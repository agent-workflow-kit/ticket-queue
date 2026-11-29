"""The reader for user-supplied files (docs/interface.md, Trust boundary).

Used for ``--query-file``, ``--reason-file``, ``goals_file`` and the config files. One open, one
read: the path is opened once with ``O_RDONLY|O_NONBLOCK|O_NOFOLLOW|O_CLOEXEC`` and everything
after works on the descriptor, so a swap of the path between check and read changes nothing.

- The last path component is never followed (a symlink is refused and named; an intermediate
  link is followed, but the descriptor's resolved path is checked next).
- ``fstat`` must show a regular file; a FIFO therefore never blocks, a device is never read.
- The descriptor's resolved path (``/proc/self/fd/N`` on Linux, ``F_GETPATH`` on macOS,
  ``realpath`` on other platforms; a failed lookup on Linux or macOS refuses the file) under
  ``/proc``, ``/sys`` or ``/dev`` is refused.
- At most the cap plus one byte is read; more is an error. ``-`` reads stdin with the same cap.
- The text is strict UTF-8 (no replacement, no surrogate escapes). NUL and control characters
  are valid text here: the caller judges them (a query refuses them, a reason is sanitized).
- Errors name the flag and the (sanitized) path, never any content.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Callable
from typing import BinaryIO

from . import render
from .exitcodes import TqError

QUERY_CAP = 4096
REASON_CAP = 4096
GOALS_CAP = 16 * 1024
CONFIG_CAP = 256 * 1024

OPEN_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NOCTTY", 0)
_REFUSED_ROOTS = ("/proc", "/sys", "/dev")
_CHUNK = 64 * 1024


def is_refused_location(resolved: str) -> bool:
    """True when an absolute, resolved path is ``/proc``, ``/sys`` or ``/dev`` or inside one."""
    return any(resolved == root or resolved.startswith(root + "/") for root in _REFUSED_ROOTS)


def fd_path(fd: int, path: str | None = None) -> str | None:
    """The descriptor's resolved path, or ``None`` when the platform cannot say.

    Linux reads ``/proc/self/fd/N`` and macOS asks ``F_GETPATH``; a failure there is ``None``
    (the caller refuses), never a second resolution of the path, which a swap could redirect.
    Only on other platforms is ``realpath`` the best available answer (of ``path``, or of
    ``/dev/fd/N`` when the caller opened relative to a directory descriptor and has no path).
    """
    if sys.platform.startswith("linux"):
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            import fcntl

            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)  # type: ignore[attr-defined]
            return os.fsdecode(raw.split(b"\0", 1)[0])
        except (ImportError, AttributeError, OSError):
            return None
    return os.path.realpath(path if path is not None else f"/dev/fd/{fd}")


def _shown(path: str) -> str:
    return render.sanitize_line(path, max_chars=120)


def _error(what: str, text: str, *, unsafe: bool = False) -> TqError:
    return TqError(
        "invalid_argument",
        f"{what}: {text}",
        reason="unsafe_path" if unsafe else None,
    )


def _decode(data: bytes, what: str, name: str) -> str:
    try:
        return data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        # The offset is a number about the input, not content.
        raise _error(what, f"{name} is not valid UTF-8") from None


def _too_big(what: str, name: str, cap: int) -> TqError:
    return _error(what, f"{name} is larger than {cap} bytes")


def _read_capped(read: Callable[[int], bytes | None], cap: int, what: str, name: str) -> bytes:
    """Read until EOF or ``cap + 1`` bytes; more than ``cap`` is an error."""
    chunks: list[bytes] = []
    total = 0
    while total <= cap:
        want = min(_CHUNK, cap + 1 - total)
        try:
            chunk = read(want)
        except OSError as exc:
            raise _error(what, f"{name} cannot be read ({_errname(exc)})") from None
        if chunk is None:  # a non-blocking source with no data yet is not the end of the input
            raise _error(what, f"{name} is not ready")
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > cap:
        raise _too_big(what, name, cap)
    return b"".join(chunks)


def _errname(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "error")


def read_text_file(
    path: str | os.PathLike[str],
    *,
    cap: int,
    what: str,
    stdin: BinaryIO | None = None,
) -> str:
    """Read a user-supplied text file (or stdin for ``-``) by the trust-boundary rules.

    ``what`` names the flag or setting for error messages. Raises ``TqError`` exit 2
    ``invalid_argument`` (reason ``unsafe_path`` for a link, a non-regular file or a refused
    location).
    """
    raw = os.fspath(path)
    if raw == "-":
        source = stdin if stdin is not None else getattr(sys.stdin, "buffer", None)
        if source is None:
            raise _error(what, "standard input is not available")
        return _decode(_read_capped(source.read, cap, what, "standard input"), what, "input")
    name = _shown(raw)
    try:
        fd = os.open(raw, OPEN_FLAGS)
    except (ValueError, TypeError):  # an embedded NUL or an unencodable character
        raise _error(what, f"{name} is not a usable path") from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK) and os.path.islink(raw):
            raise _error(
                what, f"{name} is a symbolic link; links are refused", unsafe=True
            ) from None
        raise _error(what, f"{name} cannot be read ({_errname(exc)})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _error(what, f"{name} is not a regular file", unsafe=True)
        resolved = fd_path(fd, raw)
        if resolved is None:
            raise _error(what, f"{name} cannot be checked (its location is unknown)", unsafe=True)
        if is_refused_location(resolved):
            raise _error(what, f"{name} is under /proc, /sys or /dev", unsafe=True)
        if info.st_size > cap:
            raise _too_big(what, name, cap)
        os.set_blocking(fd, True)
        data = _read_capped(lambda n: os.read(fd, n), cap, what, name)
    finally:
        os.close(fd)
    return _decode(data, what, name)
