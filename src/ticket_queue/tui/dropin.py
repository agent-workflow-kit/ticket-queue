"""``D``: write the default query as ``config.d/90-browse-query.yaml`` (no Textual).

The file sits in the ``config.d`` next to the resolved config file (so ``XDG_CONFIG_HOME`` is
respected) and overrides ``browse.query`` of ``config.yaml``. It is written through the temp file
``config.d/.90-browse-query.tmp`` (mode 0600, never matching ``*.yaml``, exclusive, no links) and a
rename, by a safe YAML dumper. The directory must be owned by the user and not writable by group
or others; the query must parse and fit the config limit (an empty query writes ``null``, which
clears the default). A stale temp file is deleted at start (``clean_stale``).
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml

from ..exitcodes import TqError
from ..query import MAX_QUERY_CHARS, parse
from . import safefs

NAME = "90-browse-query.yaml"
TMP = ".90-browse-query.tmp"


class DropinError(Exception):
    """The default query could not be written; the message is safe to show."""


def clean_stale(directory: Path | None) -> None:
    """Delete a leftover temp file (a link is removed, never followed); quiet when unsafe."""
    if directory is None:
        return
    try:
        dir_fd = safefs.open_dir(directory, create=False)
    except safefs.Unsafe:
        return
    try:
        safefs.remove(dir_fd, TMP)
    except OSError:
        pass
    finally:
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
    try:
        safefs.replace_private(dir_fd, TMP, NAME, body.encode("utf-8"))
    except safefs.Unsafe as exc:
        raise DropinError(str(exc)) from None
    except OSError as exc:
        raise DropinError(
            f"cannot write {directory / NAME}: {os.strerror(exc.errno or 0)}"
        ) from None
    finally:
        os.close(dir_fd)
    return directory / NAME
