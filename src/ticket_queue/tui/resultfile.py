"""``--result-file`` checks at start (docs/interface.md, TUI, Result file; no Textual).

Before the interface starts, an existing path is accepted only when it is a regular file owned by
the user that is empty or holds a valid ``browse-result.json`` document of at most 4 KiB; it is
then removed (the previous run's answer). Anything else (a link, a directory, a FIFO, a file of
another user, an oversized or invalid one) exits 2 ``invalid_argument`` with the reason
``result_file_exists``; a missing or unwritable parent directory exits 2 ``invalid_argument``.
The file is opened once (``O_NOFOLLOW``, ``O_NONBLOCK``) and judged by its descriptor, so a FIFO
never blocks and a swap of the path changes nothing. Messages carry the sanitized path only.

TODO(#41): writing the result (temp file, rename, cancel hygiene) and schema-validating what is
written belong to the actions issue; this module only judges what is already there.
"""

from __future__ import annotations

import json
import os
import stat

from .. import inputfile, render
from ..exitcodes import TqError

CAP = 4096
_INTENTS = ("start", "open", "back")


def _shown(path: str) -> str:
    return render.sanitize_line(path, max_chars=120)


def _refused(path: str, why: str) -> TqError:
    return TqError(
        "invalid_argument",
        f"--result-file: {_shown(path)} {why}",
        reason="result_file_exists",
    )


def _is_text(value: object, limit: int = 200) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def valid_document(data: object) -> bool:
    """True when ``data`` has the shape of ``schemas/cli/browse-result.json`` (ids only)."""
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
        if not (_is_text(item["key"]) and _is_text(item["site"])):
            return False
        if item["board"] is not None and not _is_text(item["board"]):
            return False
    return True


def _check_existing(path: str) -> None:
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
    if not data:
        return
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _refused(path, "exists and is not a browse result document") from None
    if not valid_document(document):
        raise _refused(path, "exists and is not a browse result document")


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
        _check_existing(path)
        try:
            os.unlink(path)
        except OSError:
            raise _refused(path, "exists and cannot be removed") from None
    parent = os.path.dirname(os.path.abspath(path))
    if not (os.path.isdir(parent) and os.access(parent, os.W_OK | os.X_OK)):
        raise TqError(
            "invalid_argument",
            f"--result-file: the directory of {_shown(path)} is missing or not writable",
        )
