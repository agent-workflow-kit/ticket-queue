"""Saved named views of ``browse`` (docs/interface.md, Saved views; design D-37). No Textual.

A view is a ``name`` and a ``query`` (the ``list --query`` grammar) under the top-level ``views``
list of the config file or of any drop-in. The list is read *leniently*: an entry that is not
valid is skipped with a one-line note (``ViewSet.notes``), never an error, so a bad view cannot
stop ``browse`` or any other command. Notes name the file and the entry's position and never echo
the entry's content (a name or query may be hostile text).

Layers are read in load order (``config.yaml``, then the drop-ins in lexical order); the lists of
all layers add up. A name that repeats (ignoring case, after Unicode normalization) is skipped
with a note and the earlier definition wins. At most ``VIEWS_MAX`` valid views are kept and at
most ``ENTRIES_MAX`` entries of one list are looked at.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .exitcodes import TqError
from .query import MAX_QUERY_CHARS, parse

NAME_MAX = 40
QUERY_MAX = MAX_QUERY_CHARS  # 1000 characters, like browse.query
VIEWS_MAX = 50
ENTRIES_MAX = 200
NOTES_MAX = 20
KEYS = frozenset({"name", "query"})
NAME_PUNCTUATION = " ._-"

# The drop-in the TUI writes (the only file it ever changes).
OWN_SOURCE = "config.d/50-views.yaml"


@dataclass(frozen=True)
class View:
    name: str
    query: str
    source: str  # the file label the view came from, e.g. ``config.yaml``


@dataclass(frozen=True)
class ViewSet:
    views: tuple[View, ...] = ()
    notes: tuple[str, ...] = field(default=())
    skipped: int = 0  # entries skipped (a list that is not a list counts 1); notes are capped

    def find(self, name: str) -> View | None:
        key = fold(name)
        return next((v for v in self.views if fold(v.name) == key), None)

    def summary(self) -> str:
        """One line for the status line and ``validate`` (empty when nothing was skipped)."""
        if not self.notes:
            return ""
        skipped = max(self.skipped, 1)
        more = "" if skipped == 1 else f" (+{skipped - 1} more)"
        return f"views: skipped {skipped}: {self.notes[0]}{more}"


_INVISIBLE_MARKS = frozenset("\u034f")  # combining grapheme joiner; variation selectors are ranges


def fold(name: str) -> str:
    return normal(name).casefold()


def normal(name: str) -> str:
    """The stored form of a name: Unicode NFC (so a decomposed ``e`` + accent is one letter)."""
    return unicodedata.normalize("NFC", name)


def name_problem(name: object) -> str | None:
    """Why ``name`` is not a valid view name (None when it is).

    1 to 40 characters; letters and digits of any script, plus space, ``.``, ``_`` and ``-``
    inside; it starts with a letter or digit and ends with a letter, digit or combining mark;
    combining marks are allowed after the first character. Control, format and invisible
    characters (zero-width joiners included) are none of these, so they cannot appear.
    """
    if not isinstance(name, str):
        return "name must be text"
    name = normal(name)
    if not 1 <= len(name) <= NAME_MAX:
        return f"name must be 1 to {NAME_MAX} characters"
    if any(
        c in _INVISIBLE_MARKS or "\ufe00" <= c <= "\ufe0f" or "\U000e0100" <= c <= "\U000e01ef"
        for c in name
    ):
        return "name must not hold invisible combining marks"
    if _kind(name[0]) not in "LN":
        return "name must start with a letter or digit"
    if _kind(name[-1]) not in "LNM":
        return "name must end with a letter or digit"
    if not all(_kind(c) in "LNM" or c in NAME_PUNCTUATION for c in name):
        return "name may hold letters, digits, combining marks, space, '.', '_' and '-' only"
    return None


def _kind(char: str) -> str:
    """The major Unicode category of ``char``: L letter, N number, M mark, others."""
    return unicodedata.category(char)[0]


def query_problem(query: object, *, detail: bool = True) -> str | None:
    """Why ``query`` cannot be a view's query (None when it is): one line, parses, within caps."""
    if not isinstance(query, str):
        return "query must be text"
    if not query.strip():
        return "query must not be empty"
    if len(query) > QUERY_MAX:
        return f"query is longer than {QUERY_MAX} characters"
    if any(c in query for c in "\n\r\t"):
        return "query must be one line"
    try:
        parse(query)
    except TqError as exc:
        return f"query is not valid: {exc.message}" if detail else "query is not valid"
    return None


def entry_problem(entry: object) -> str | None:
    if not isinstance(entry, dict):
        return "not a mapping with name and query"
    extra = set(entry) - KEYS
    if extra:
        return "unknown key"
    if "name" not in entry or "query" not in entry:
        return "needs name and query"
    return name_problem(entry["name"]) or query_problem(entry["query"], detail=False)


def build(layers: Sequence[tuple[str, Any]]) -> ViewSet:
    """The valid views of ``(source label, raw value of its views key)`` layers, in order."""
    views: list[View] = []
    notes: list[str] = []
    seen: set[str] = set()
    skipped = 0

    def note(text: str) -> None:
        nonlocal skipped
        skipped += 1
        if len(notes) < NOTES_MAX:
            notes.append(text)

    for source, raw in layers:
        if raw is None:
            continue
        if not isinstance(raw, list):
            note(f"{source}: views must be a list")
            continue
        for index, entry in enumerate(raw[:ENTRIES_MAX], start=1):
            where = f"{source} views[{index}]"
            problem = entry_problem(entry)
            if problem is not None:
                note(f"{where}: {problem}")
                continue
            name = normal(entry["name"])
            key = fold(name)
            if key in seen:
                note(f"{where}: duplicate name (an earlier view has it)")
            elif len(views) >= VIEWS_MAX:
                note(f"{where}: more than {VIEWS_MAX} views (skipped)")
            else:
                seen.add(key)
                views.append(View(name, entry["query"], source))
        if len(raw) > ENTRIES_MAX:
            note(f"{source}: only the first {ENTRIES_MAX} entries of views are read")
            skipped += len(raw) - ENTRIES_MAX - 1  # the note counted one; the rest are entries
    return ViewSet(tuple(views), tuple(notes), skipped)
