"""Stored ticket objects (the read side of the single ticket writer, ``ticketstore``).

``StoredTicket`` is the stable interface for readers (the query engine, eligibility, ``show``):
``fields`` are the normalized ticket fields as ticketctl returned them (a tombstone has only
``site``, ``key`` and, when they were known, ``labels``); the other attributes are the row's own
columns. Text is stored faithfully and is untrusted: it reaches a terminal or a prompt only through
``display()`` (``render``), never raw.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from . import render

_COLUMNS = (
    "ticket_json, description, description_read_at, degraded, read_at, gone_at, hidden_at, "
    "state_since, first_seen, last_seen, updated_remote"
)


@dataclass(frozen=True)
class StoredTicket:
    site: str
    key: str
    fields: dict[str, Any]
    description: str | None
    description_read_at: str | None
    degraded: bool
    read_at: str
    gone_at: str | None
    hidden_at: str | None
    state_since: str | None
    first_seen: str
    last_seen: str
    updated_remote: str | None

    @property
    def tombstone(self) -> bool:
        return self.hidden_at is not None

    def display(self) -> dict[str, Any]:
        """The fields (and the description) with every string sanitized for display."""
        out = sanitize_value(self.fields)
        if self.description is not None:
            out["description"] = render.sanitize_text(self.description)
        return out  # type: ignore[no-any-return]


def sanitize_value(value: Any) -> Any:
    """``value`` with every string passed through ``render`` (dict keys included)."""
    if isinstance(value, str):
        return render.sanitize_line(value)
    if isinstance(value, list):
        return [sanitize_value(v) for v in value]
    if isinstance(value, dict):
        return {render.sanitize_line(str(k)): sanitize_value(v) for k, v in value.items()}
    return value


def decode_description(stored: str | None) -> str | None:
    """The description column holds a JSON string (so NUL and lone surrogates survive)."""
    return None if stored is None else str(json.loads(stored))


def load_ticket(conn: sqlite3.Connection, site: str, key: str) -> StoredTicket | None:
    """The stored row at exactly ``(site, key)`` (no alias is resolved here)."""
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM tickets WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    return None if row is None else from_row(site, key, row)


def from_row(site: str, key: str, row: Any) -> StoredTicket:
    return StoredTicket(
        site=site,
        key=key,
        fields=json.loads(row[0]),
        description=decode_description(row[1]),
        description_read_at=row[2],
        degraded=bool(row[3]),
        read_at=row[4],
        gone_at=row[5],
        hidden_at=row[6],
        state_since=row[7],
        first_seen=row[8],
        last_seen=row[9],
        updated_remote=row[10],
    )


def load_all(conn: sqlite3.Connection) -> Iterator[StoredTicket]:
    """Every stored row, tombstones included, in ``(site, key)`` order."""
    rows = conn.execute(f"SELECT site, key, {_COLUMNS} FROM tickets ORDER BY site, key")
    for row in rows:
        yield from_row(row[0], row[1], row[2:])
