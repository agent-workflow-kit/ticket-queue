"""``--result-file`` checks at start (docs/interface.md, TUI, Result file; no Textual).

Before the interface starts, an existing path is accepted only when it is a regular file owned by
the user that is empty or holds a valid ``browse-result.json`` document of at most 4 KiB; it is
then removed (the previous run's answer). Anything else (a link, a directory, a FIFO, a file of
another user, an oversized or invalid one) exits 2 ``invalid_argument`` with the reason
``result_file_exists``; a missing or unwritable parent directory exits 2 ``invalid_argument``.
The file is opened once (``O_NOFOLLOW``, ``O_NONBLOCK``) and judged by its descriptor, so a FIFO
never blocks and a swap of the path changes nothing. Messages carry the sanitized path only.

``build`` and ``write`` are the other half (issue #41): the document is validated against the
schema's rules (``valid_document``) before anything touches the disk, written to an exclusive
temp file (``O_EXCL|O_NOFOLLOW``, mode 0600) in the target's directory by a directory descriptor
and renamed over the target; a symlink or non-regular target is refused, and a rename never
follows a symlink, so a swap between the check and the rename cannot write elsewhere. ``discard``
removes what ``write`` made when a signal arrived meanwhile (a signal exit leaves no file).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence

from .. import inputfile, render
from ..exitcodes import TqError

CAP = 4096
_INTENTS = ("start", "open", "back")
# Patterns of schemas/defs.json (key, site_name, board_name), matched whole like JSON Schema.
_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
_SITE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_BOARD = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_KEY_MAX = 128


def _shown(path: str) -> str:
    return render.sanitize_line(path, max_chars=120)


def _refused(path: str, why: str) -> TqError:
    return TqError(
        "invalid_argument",
        f"--result-file: {_shown(path)} {why}",
        reason="result_file_exists",
    )


def valid_document(data: object) -> bool:
    """True when ``data`` satisfies ``schemas/cli/browse-result.json`` (same patterns, limits)."""
    if not isinstance(data, dict) or set(data) != {"intent", "selected"}:
        return False
    intent, selected = data["intent"], data["selected"]
    if intent not in _INTENTS or not isinstance(selected, list):
        return False
    if intent == "start" and len(selected) != 1:
        return False
    for item in selected:
        if not isinstance(item, dict) or set(item) != {"key", "site", "board"}:
            return False
        key, site, board = item["key"], item["site"], item["board"]
        if not (isinstance(key, str) and len(key) <= _KEY_MAX and _KEY.fullmatch(key)):
            return False
        if not (isinstance(site, str) and _SITE.fullmatch(site)):
            return False
        if board is not None and not (isinstance(board, str) and _BOARD.fullmatch(board)):
            return False
    return True


def _check_existing(path: str) -> tuple[int, int]:
    """Judge the file by its descriptor; its ``(st_dev, st_ino)``."""
    try:
        fd = os.open(path, inputfile.OPEN_FLAGS)
    except OSError as exc:
        raise _refused(path, "cannot be used (a link or unreadable)") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _refused(path, "exists and is not a regular file")
        if info.st_uid != os.geteuid():
            raise _refused(path, "exists and is not owned by you")
        if info.st_size > CAP:
            raise _refused(path, f"exists and is larger than {CAP} bytes")
        data = os.read(fd, CAP + 1)
    finally:
        os.close(fd)
    if len(data) > CAP:
        raise _refused(path, f"exists and is larger than {CAP} bytes")
    identity = (info.st_dev, info.st_ino)
    if not data:
        return identity
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _refused(path, "exists and is not a browse result document") from None
    if not valid_document(document):
        raise _refused(path, "exists and is not a browse result document")
    return identity


def _before_remove() -> None:
    """Test seam: runs between the check and the removal."""


def _remove_checked(path: str, identity: tuple[int, int]) -> None:
    """Unlink ``path`` only while it is still the file that was judged (same device and inode)."""
    parent, name = os.path.split(os.path.abspath(path))
    try:
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise _refused(path, "exists and cannot be removed") from None
    try:
        _before_remove()
        try:
            now = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        if (now.st_dev, now.st_ino) != identity or not stat.S_ISREG(now.st_mode):
            raise _refused(path, "changed while it was being checked")
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        raise _refused(path, "exists and cannot be removed") from None
    finally:
        os.close(dir_fd)


def prepare(path: str) -> None:
    """Judge ``path`` as the result file; remove an old result. Raises ``TqError`` (exit 2)."""
    try:
        os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        exists = False
    except (OSError, ValueError):
        raise TqError(
            "invalid_argument", f"--result-file: {_shown(path)} is not a usable path"
        ) from None
    else:
        exists = True
    if exists:
        _remove_checked(path, _check_existing(path))
    parent = os.path.dirname(os.path.abspath(path))
    if not (os.path.isdir(parent) and os.access(parent, os.W_OK | os.X_OK)):
        raise TqError(
            "invalid_argument",
            f"--result-file: the directory of {_shown(path)} is missing or not writable",
        )


def build(intent: str, selected: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """The document of ``intent`` and ``selected`` (ids only); ``ValueError`` when it is invalid."""
    document: dict[str, object] = {
        "intent": intent,
        "selected": [
            {"key": s.get("key"), "site": s.get("site"), "board": s.get("board")} for s in selected
        ],
    }
    if not valid_document(document):
        raise ValueError("not a valid browse result document")
    return document


def _before_rename() -> None:
    """Test seam: runs between the target check and the rename."""


def _unwritable(path: str, why: str) -> TqError:
    return TqError("unavailable", f"--result-file: {_shown(path)} was not written: {why}")


def write(path: str, document: dict[str, object]) -> tuple[int, int]:
    """Write ``document`` to ``path``; the file's ``(st_dev, st_ino)``. ``TqError`` on failure."""
    if not valid_document(document):
        raise _unwritable(path, "the document is not valid")
    data = (json.dumps(document, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    parent, name = os.path.split(os.path.abspath(path))
    try:
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise _unwritable(path, "the directory cannot be opened") from None
    temp = f".{name[:100]}.{secrets.token_hex(8)}.tmp"
    made = False
    try:
        try:
            now = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(now.st_mode) or now.st_uid != os.geteuid():
                raise _unwritable(path, "the target is a link, not a regular file or not yours")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(temp, flags, 0o600, dir_fd=dir_fd)
        made = True
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
            info = os.fstat(fd)
        finally:
            os.close(fd)
        _before_rename()
        os.rename(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        made = False
        return (info.st_dev, info.st_ino)
    except OSError as exc:
        raise _unwritable(path, exc.strerror or "an I/O error") from None
    finally:
        if made:
            try:
                os.unlink(temp, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def discard(path: str, written: tuple[int, int]) -> None:
    """Remove ``path`` when it is still the file ``write`` made (a signal exit leaves no file)."""
    try:
        _remove_checked(path, written)
    except TqError:
        pass
