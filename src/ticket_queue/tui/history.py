"""The query history of the TUI: ``browse-history`` in the state directory (no Textual).

Valid queries only (each parses; one line; at most 1000 characters), newest first, no duplicates,
at most 100 lines, mode 0600. Every line is validated again on load. A save takes a non-blocking
lock (``browse-history.lock``), reads what other running instances saved, merges (the new query
first, then ours, then theirs), and replaces the file by temp file and rename; when another
instance holds the lock the save is dropped (``remember`` returns None). A link, a foreign owner
or open permissions make the file ignored on load and refused on save.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path

from .. import statedir
from ..exitcodes import TqError
from ..query import MAX_QUERY_CHARS, parse
from . import safefs

NAME = "browse-history"
LOCK = "browse-history.lock"
TMP = "browse-history.tmp"
MAX_LINES = 100
MAX_LINE = MAX_QUERY_CHARS
_CAP = MAX_LINES * (MAX_LINE + 1) * 4  # bytes read at most (UTF-8 is up to 4 per character)


def _valid(line: str) -> bool:
    if not line or len(line) > MAX_LINE or "\n" in line or "\r" in line:
        return False
    try:
        parse(line)
    except TqError:
        return False
    return True


def _decode(data: bytes) -> list[str]:
    out: list[str] = []
    for raw in data.split(b"\n"):
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if _valid(line) and line not in out:
            out.append(line)
        if len(out) >= MAX_LINES:
            break
    return out


def load(directory: Path | None = None) -> list[str]:
    """The saved queries, newest first (empty when there is no usable file)."""
    where = directory or statedir.state_directory()
    try:
        dir_fd = safefs.open_dir(where, create=False)
    except safefs.Unsafe:
        return []
    try:
        data = safefs.read_private(dir_fd, NAME, cap=_CAP)
    finally:
        os.close(dir_fd)
    return [] if data is None else _decode(data)


def remember(
    query: str, *, known: list[str] | None = None, directory: Path | None = None
) -> list[str] | None:
    """Save ``query`` as the newest entry; the merged list, or None when nothing was saved.

    ``known`` is the list this instance holds (what it loaded and added). None: the query is not
    valid, the lock is held by another instance, or the directory or file is not safe.
    """
    if not _valid(query):
        return None
    where = directory or statedir.state_directory()
    try:
        dir_fd = safefs.open_dir(where, create=True)
    except (safefs.Unsafe, OSError):
        return None
    try:
        lock = os.open(
            LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd
        )
    except OSError:
        os.close(dir_fd)
        return None
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        saved = safefs.read_private(dir_fd, NAME, cap=_CAP)
        theirs = [] if saved is None else _decode(saved)
        merged: list[str] = [query]
        for line in [*(known or []), *theirs]:
            if line not in merged and _valid(line):
                merged.append(line)
        merged = merged[:MAX_LINES]
        try:
            safefs.replace_private(
                dir_fd, TMP, NAME, ("".join(f"{line}\n" for line in merged)).encode("utf-8")
            )
        except (safefs.Unsafe, OSError):
            return None
        return merged
    finally:
        os.close(lock)
        os.close(dir_fd)
