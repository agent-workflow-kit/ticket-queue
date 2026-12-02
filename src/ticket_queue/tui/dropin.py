"""``D``: write the default query as ``config.d/90-browse-query.yaml`` (no Textual).

The file sits in the ``config.d`` next to the resolved config file (so ``XDG_CONFIG_HOME`` is
respected) and overrides ``browse.query`` of ``config.yaml``. It is written through the temp file
``config.d/.90-browse-query.tmp`` (mode 0600, never matching ``*.yaml``, exclusive, no links) and a
rename, by a safe YAML dumper. The directory must be owned by the user and not writable by group
or others; the query must parse and fit the config limit (an empty query writes ``null``, which
clears the default). A write holds a non-blocking lock on ``config.d/.90-browse-query.lock``
(another instance writing makes ``D`` fail with a message); ``clean_stale`` deletes a leftover temp
file at start only when no instance holds that lock (an absent lock file means nobody writes). A
directory at the temp name is removed when empty; when it is not, the error names the temp path.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path

import yaml

from ..exitcodes import TqError
from ..query import MAX_QUERY_CHARS, parse
from . import safefs

NAME = "90-browse-query.yaml"
TMP = ".90-browse-query.tmp"
LOCK = ".90-browse-query.lock"


class DropinError(Exception):
    """The default query could not be written; the message is safe to show."""


def clean_stale(directory: Path | None) -> None:
    """Delete a leftover temp file (a link is removed, never followed); quiet when unsafe.

    A temp file of an instance that holds the write lock is left alone.
    """
    if directory is None:
        return
    try:
        dir_fd = safefs.open_dir(directory, create=False)
    except safefs.Unsafe:
        return
    lock = -1
    try:
        try:
            lock = os.open(LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            pass  # nobody ever wrote here: nobody is writing now
        except OSError:
            return
        if lock >= 0:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # another instance is writing
        safefs.remove(dir_fd, TMP)
    except OSError:
        pass
    finally:
        if lock >= 0:
            os.close(lock)
        os.close(dir_fd)


def write_default(directory: Path | None, query: str) -> Path:
    """Write ``query`` as the default; the path of the drop-in."""
    if directory is None:
        raise DropinError("there is no config directory to write the default query into")
    if len(query) > MAX_QUERY_CHARS or "\n" in query or "\r" in query:
        raise DropinError("the query must be one line of at most 1000 characters")
    try:
        parse(query)
    except TqError as exc:
        raise DropinError(f"the query is not valid: {exc.message}") from None
    body = yaml.safe_dump({"browse": {"query": query or None}}, default_flow_style=False)
    try:
        dir_fd = safefs.open_dir(directory, create=True)
    except safefs.Unsafe as exc:
        raise DropinError(str(exc)) from None
    except OSError as exc:
        raise DropinError(f"cannot create {directory}: {os.strerror(exc.errno or 0)}") from None
    lock = -1
    try:
        try:
            lock = os.open(
                LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd
            )
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DropinError("another instance is writing the default query; try again") from None
        except OSError as exc:
            raise DropinError(
                f"cannot lock {directory / LOCK}: {os.strerror(exc.errno or 0)}"
            ) from None
        try:
            safefs.replace_private(dir_fd, TMP, NAME, body.encode("utf-8"))
        except safefs.Unsafe as exc:
            raise DropinError(str(exc)) from None
        except OSError as exc:
            # The failing file is the one the OS names (the temp file, a directory in its way).
            culprit = directory / (exc.filename if isinstance(exc.filename, str) else NAME)
            raise DropinError(f"cannot write {culprit}: {os.strerror(exc.errno or 0)}") from None
    finally:
        if lock >= 0:
            os.close(lock)
        os.close(dir_fd)
    return directory / NAME
