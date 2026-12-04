"""Write the saved views of ``browse`` to ``config.d/50-views.yaml`` (no Textual; design D-37).

The only file the TUI writes for views; ``config.yaml`` and every other drop-in are never touched.
Each change (``add``, ``rename``, ``delete``) runs under a non-blocking lock on
``config.d/.50-views.lock`` and **re-reads the file under the lock before writing**, so two
instances never lose each other's change (an edit of the same view: the later one wins).

Safety rules: the directory must be owned by the user and closed to group and others; the file is
refused when it is a link, not a regular file or not owned by the user; a file that does not parse
(or whose ``views`` is not a list) is **never overwritten**: the change is refused with a message;
every other top-level key of the file, and every entry this module did not touch (also an invalid
one), is written back unchanged (comments are not kept: the file is dumped by a safe dumper). The
new text is checked to load back, then written to the temp file ``config.d/.50-views.tmp`` (mode
0600, exclusive, never matching ``*.yaml``), synced and renamed over the file, so a failure at any
step leaves the old file whole.
"""

from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from .. import config, views
from ..exitcodes import TqError
from ..yamlsafe import _RESOLVERS, YamlRefused, load_yaml
from . import safefs

NAME = "50-views.yaml"
TMP = ".50-views.tmp"
LOCK = ".50-views.lock"


class ViewsFileError(Exception):
    """A views change was refused or failed; the message is safe to show."""


_NON_TEXT = re.compile("|".join(f"(?:{pattern})" for _name, pattern, _first in _RESOLVERS))


class _Dumper(yaml.SafeDumper):
    """A safe dumper that quotes every string the strict loader would not read back as text.

    PyYAML leaves ``1e3`` or ``0o17`` plain (its own resolver wants a dot or only knows 0o as
    text), but the project's loader reads them as numbers.
    """


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = '"' if _NON_TEXT.fullmatch(data) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _represent_str)


def _read(dir_fd: int, directory: Path) -> dict[str, Any]:
    what = f"{directory / NAME}"
    try:
        text = config._read_text(NAME, what, dir_fd=dir_fd)  # noqa: SLF001 - the loader's reader
    except FileNotFoundError:
        return {}
    except TqError as exc:
        raise ViewsFileError(f"{exc.message} (not changed)") from None
    try:
        return config._parse(text, what)  # noqa: SLF001
    except TqError as exc:
        raise ViewsFileError(f"{exc.message} (not changed; fix or remove the file)") from None


def _entries(doc: dict[str, Any]) -> list[Any]:
    raw = doc.get("views")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ViewsFileError(f"views in {NAME} is not a list (not changed)")
    return raw


def _index(entries: list[Any], name: str) -> int | None:
    """The first *valid* entry named ``name``: an entry the loader skips is never the target."""
    key = views.fold(name)
    for i, entry in enumerate(entries):
        if views.entry_problem(entry) is None and views.fold(entry["name"]) == key:
            return i
    return None


def _valid_count(entries: list[Any]) -> int:
    return sum(views.entry_problem(e) is None for e in entries)


def _modify(directory: Path | None, change: Callable[[list[Any]], None]) -> None:
    if directory is None:
        raise ViewsFileError("there is no config directory to write the views into")
    try:
        dir_fd = safefs.open_dir(directory, create=True)
    except safefs.Unsafe as exc:
        raise ViewsFileError(str(exc)) from None
    except OSError as exc:
        raise ViewsFileError(f"cannot create {directory}: {os.strerror(exc.errno or 0)}") from None
    lock = -1
    try:
        try:
            lock = os.open(
                LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd
            )
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ViewsFileError("another instance is writing the views; try again") from None
        except OSError as exc:
            raise ViewsFileError(
                f"cannot lock {directory / LOCK}: {os.strerror(exc.errno or 0)}"
            ) from None
        doc = _read(dir_fd, directory)  # fresh, under the lock
        entries = _entries(doc)
        change(entries)
        doc["views"] = entries
        body = yaml.dump(
            doc, Dumper=_Dumper, default_flow_style=False, sort_keys=False, allow_unicode=True
        )
        data = body.encode("utf-8")
        if len(data) > config.CONFIG_FILE_MAX:
            raise ViewsFileError(
                f"{NAME} would be larger than {config.CONFIG_FILE_MAX // 1024} KiB"
            )
        try:
            if load_yaml(body) != doc:
                raise ViewsFileError("the views file would not load back as written (not changed)")
        except YamlRefused:
            raise ViewsFileError(
                "the views file would not load back as written (not changed)"
            ) from None
        try:
            safefs.replace_private(dir_fd, TMP, NAME, data)
        except safefs.Unsafe as exc:
            raise ViewsFileError(str(exc)) from None
        except OSError as exc:
            culprit = directory / (exc.filename if isinstance(exc.filename, str) else NAME)
            raise ViewsFileError(f"cannot write {culprit}: {os.strerror(exc.errno or 0)}") from None
    finally:
        if lock >= 0:
            os.close(lock)
        os.close(dir_fd)


def _check_new(name: str, query: str | None) -> None:
    problem = views.name_problem(name) or (None if query is None else views.query_problem(query))
    if problem is not None:
        raise ViewsFileError(problem)


def add(
    directory: Path | None, name: str, query: str, *, taken: frozenset[str] = frozenset()
) -> None:
    """Add a view. ``taken`` holds the folded names other files define (a name must be new; they
    also count against the 50 views cap)."""
    _check_new(name, query)
    name = views.normal(name)

    def change(entries: list[Any]) -> None:
        if _index(entries, name) is not None or views.fold(name) in taken:
            raise ViewsFileError("a view with this name already exists")
        if len(taken) + _valid_count(entries) >= views.VIEWS_MAX:
            raise ViewsFileError(f"at most {views.VIEWS_MAX} views")
        if len(entries) >= views.ENTRIES_MAX:
            raise ViewsFileError(f"{NAME} already holds {views.ENTRIES_MAX} entries")
        entries.append({"name": name, "query": query})

    _modify(directory, change)


def rename(
    directory: Path | None, old: str, new: str, *, taken: frozenset[str] = frozenset()
) -> None:
    _check_new(new, None)
    new = views.normal(new)

    def change(entries: list[Any]) -> None:
        at = _index(entries, old)
        if at is None:
            raise ViewsFileError(f"that view is not in {NAME}")
        clash = _index(entries, new)
        if (clash is not None and clash != at) or (
            views.fold(new) in taken and views.fold(new) != views.fold(old)
        ):
            raise ViewsFileError("a view with this name already exists")
        entries[at]["name"] = new

    _modify(directory, change)


def delete(directory: Path | None, name: str) -> None:
    def change(entries: list[Any]) -> None:
        at = _index(entries, name)
        if at is None:
            raise ViewsFileError(f"that view is not in {NAME}")
        del entries[at]

    _modify(directory, change)


def clean_stale(directory: Path | None) -> None:
    """Delete a leftover temp file at start, only while holding the lock (as ``dropin``)."""
    if directory is None:
        return
    try:
        dir_fd = safefs.open_dir(directory, create=False)
    except safefs.Unsafe:
        return
    lock = -1
    try:
        try:
            os.stat(TMP, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return  # nothing to clean: do not even create the lock file
        lock = os.open(
            LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd
        )
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        safefs.remove(dir_fd, TMP)
    except OSError:
        pass
    finally:
        if lock >= 0:
            os.close(lock)
        os.close(dir_fd)
