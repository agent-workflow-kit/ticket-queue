"""Which stored tickets the ``hidden`` rule fails (shared by reads and writes; #95)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from . import model
from .hiddenrules import HiddenRules
from .rules import is_hidden


def hidden_among(
    conn: sqlite3.Connection, hidden: HiddenRules, idents: Iterable[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The ``idents`` whose stored row ``rules.is_hidden`` hides (a tombstone, or a row the current
    config hides). A key with no row, or a row that cannot be read, is not hidden."""
    out: set[tuple[str, str]] = set()
    for site, key in idents:
        try:
            stored = model.load_ticket(conn, site, key)
        except ValueError:
            continue
        if stored is not None and is_hidden(stored, hidden):
            out.add((site, key))
    return out
