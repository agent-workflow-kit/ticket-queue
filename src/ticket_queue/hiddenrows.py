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
    config hides). A key with no row is not hidden. A row that cannot be read fails closed: its
    hidden status is unknown, so it is treated as hidden and nothing about it is ever printed
    (D-34)."""
    out: set[tuple[str, str]] = set()
    for site, key in idents:
        if model.is_undecodable(site, key):  # no key names it: damaged, fail closed (D-35)
            out.add((site, key))
            continue
        try:
            stored = model.load_ticket(conn, site, key)
        except model.UnreadableRow:
            out.add((site, key))
            continue
        if stored is not None and is_hidden(stored, hidden):
            out.add((site, key))
    return out
