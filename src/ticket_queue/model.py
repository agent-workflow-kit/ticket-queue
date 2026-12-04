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

MAX_ROW_BYTES = 8 << 20  # a stored ticket larger than this is not one this tool wrote

# The two JSON columns are read as BLOBs and decoded here: a value that is not valid UTF-8 (or not
# even text) must be an unreadable row, not an error of the cursor that reads the rows after it.
# Only the first ``MAX_ROW_BYTES + 1`` bytes are read, so an oversized value is never materialised.
TICKET_BLOB = f"substr(CAST({{p}}ticket_json AS BLOB), 1, {MAX_ROW_BYTES + 1})"
TICKET_BLOB_SQL = TICKET_BLOB.format(p="")
_COLUMNS = (
    TICKET_BLOB + ", substr(CAST({p}description AS BLOB), 1, " + str(MAX_ROW_BYTES + 1) + "), "
    "{p}description_read_at, "
    "{p}degraded, {p}read_at, {p}gone_at, {p}hidden_at, {p}state_since, {p}first_seen, "
    "{p}last_seen, {p}updated_remote"
)


class UnreadableRow(ValueError):
    """A stored ticket row that is not a readable ticket (issue #120, D-34).

    The message never carries stored content: it names the kind of damage only. ``hidden`` is
    true when the row's ``hidden_at`` is set: a damaged tombstone is hidden like a healthy one.
    """

    hidden: bool = False


UNDECODABLE_PREFIX = "\x00"


def tolerant_text(raw: bytes) -> str:
    """Decode a stored TEXT value; one that is not valid UTF-8 never raises (D-35).

    Valid UTF-8 decodes as SQLite's default does. Anything else becomes the value's bytes as
    backslash escapes behind a NUL: no key, board, timestamp or JSON text can equal or parse as it
    (a leading NUL is not JSON, not a timestamp, and no stored identifier starts with one), so a
    reader that cannot make sense of a damaged value treats it as it treats any other value it
    cannot make sense of, instead of dying on ``sqlite3.OperationalError``.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return UNDECODABLE_PREFIX + raw.decode("utf-8", "backslashreplace")


def is_undecodable(*values: object) -> bool:
    """Whether any of ``values`` is text ``tolerant_text`` made of bytes that were not UTF-8.

    Such a site, key or board names nothing: a row that holds one is damaged, never shown, and
    handled like a row of a hidden ticket (silent, fail closed, D-35).
    """
    return any(isinstance(v, str) and v.startswith(UNDECODABLE_PREFIX) for v in values)


def damaged_rowids(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> list[int]:
    """The ``rowid`` of every row of ``table`` whose identifying ``columns`` hold damaged text.

    No string names such a row (the escaped text never equals the stored bytes), so the caller
    deletes it by ``rowid``, silently: no record, no event, not counted (D-35). ``table`` and
    ``columns`` are constants of the caller.
    """
    if not _may_be_damaged(conn, table, columns):
        return []
    rows = conn.execute(f"SELECT rowid, {', '.join(columns)} FROM {table}").fetchall()  # noqa: S608
    return [r[0] for r in rows if is_undecodable(*r[1:])]


def _may_be_damaged(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> bool:
    """False only when no row of ``table`` can hold damaged text in ``columns``: one pass in C.

    A TEXT value is damaged (``is_undecodable``) when its bytes are not UTF-8 or it starts with a
    NUL. Every value of every column is joined by 0x1f into one BLOB (which the connection's text
    factory does not touch) and decoded once; 0x1f is ASCII, so it ends any pending multibyte
    sequence and never makes bytes valid or invalid, and every value but the first follows one.
    A NULL column joins as an empty string. The probe errs only towards "maybe": a BLOB or other
    non-TEXT value that is not UTF-8, or a value holding 0x1f then NUL, makes it say so (the
    caller then scans row by row, which is what decides). A result too big for SQLite to build is
    "maybe" too.
    """
    joined = " || x'1f' || ".join(f"coalesce({c}, '')" for c in columns)
    try:
        row = conn.execute(
            f"SELECT CAST(group_concat({joined}, x'1f') AS BLOB) FROM {table}"  # noqa: S608
        ).fetchone()
    except (sqlite3.DataError, sqlite3.OperationalError):  # "string or blob too big"
        return True
    if row[0] is None:
        return False
    data = bytes(row[0])
    if data.startswith(b"\x00") or b"\x1f\x00" in data:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def ident_text(raw: Any) -> str:
    """A ``site`` or ``key`` column read as ``CAST(.. AS BLOB)``, as text that never raises.

    Bytes that are not UTF-8 become backslash escapes: such a value is no key anything can name,
    its row is unreadable (``decode_fields`` finds the row does not name itself).
    """
    if isinstance(raw, (bytes, memoryview)):
        return bytes(raw).decode("utf-8", "backslashreplace")
    return str(raw)


def decode_labels(raw: Any) -> tuple[str, ...] | None:
    """The labels of a stored ``labels_json`` (a BLOB, text or None), or None when unreadable."""
    try:
        if isinstance(raw, (bytes, memoryview)):
            raw = bytes(raw).decode("utf-8")
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return tuple(value)
    return None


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


def _text(raw: Any, what: str) -> str:
    if isinstance(raw, memoryview):
        raw = bytes(raw)
    if isinstance(raw, bytes):
        if len(raw) > MAX_ROW_BYTES:
            raise UnreadableRow(f"{what} is too large")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise UnreadableRow(f"{what} is not UTF-8") from None
    if isinstance(raw, str):
        if len(raw) > MAX_ROW_BYTES:
            raise UnreadableRow(f"{what} is too large")
        return raw
    raise UnreadableRow(f"{what} is not text")


def _reject_constant(_name: str) -> Any:
    raise ValueError("not a JSON number")


def _loads(raw: Any, what: str) -> Any:
    try:
        return json.loads(_text(raw, what), parse_constant=_reject_constant)
    except UnreadableRow:
        raise
    except (ValueError, RecursionError):
        raise UnreadableRow(f"{what} is not valid JSON") from None


def decode_description(stored: Any) -> str | None:
    """The description column holds a JSON string (so NUL and lone surrogates survive)."""
    if stored is None:
        return None
    value = _loads(stored, "the description")
    if not isinstance(value, str):
        raise UnreadableRow("the description is not a string")
    return value


def _list_of_str(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


# The fields every reader indexes by shape, with the check a stored value must pass when present
# (a missing field is unknown, as for a tombstone or a stub; a null is a field ticketctl read as
# empty). ``site`` and ``key`` are required and must be the row's own.
_SHAPES: dict[str, Any] = {
    "title": lambda v: isinstance(v, str),
    "status": lambda v: isinstance(v, dict),
    "labels": _list_of_str,
    "incomplete": _list_of_str,
    "sprints": lambda v: isinstance(v, list),
    "blocked": lambda v: isinstance(v, dict),
    "priority": lambda v: isinstance(v, dict),
    "type": lambda v: isinstance(v, dict),
}


def decode_fields(raw: Any, site: str, key: str) -> dict[str, Any]:
    """The ``ticket_json`` of row ``(site, key)`` as a dict, or ``UnreadableRow``."""
    value = _loads(raw, "the ticket")
    if not isinstance(value, dict):
        raise UnreadableRow("the ticket is not an object")
    if value.get("site") != site or value.get("key") != key:
        raise UnreadableRow("the ticket does not name its own row")
    for name, ok in _SHAPES.items():
        if value.get(name) is not None and not ok(value[name]):
            raise UnreadableRow(f"the ticket field {name} has the wrong type")
    return value


def load_ticket(conn: sqlite3.Connection, site: str, key: str) -> StoredTicket | None:
    """The stored row at exactly ``(site, key)`` (no alias is resolved here)."""
    row = conn.execute(
        f"SELECT {_COLUMNS.format(p='')} FROM tickets WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    return None if row is None else from_row(site, key, row)


def load_readable(conn: sqlite3.Connection, site: str, key: str) -> StoredTicket | None:
    """``load_ticket``, or None for a row that cannot be read (as for a key with no row)."""
    try:
        return load_ticket(conn, site, key)
    except UnreadableRow:
        return None


def has_row(conn: sqlite3.Connection, site: str, key: str) -> bool:
    """Whether a ``tickets`` row exists at ``(site, key)``, readable or not."""
    return (
        conn.execute("SELECT 1 FROM tickets WHERE site = ? AND key = ?", (site, key)).fetchone()
        is not None
    )


def from_row(site: str, key: str, row: Any) -> StoredTicket:
    try:
        fields = decode_fields(row[0], site, key)
        description = decode_description(row[1])
    except UnreadableRow as err:
        err.hidden = row[6] is not None
        raise
    return StoredTicket(
        site=site,
        key=key,
        fields=fields,
        description=description,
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


def load_all(
    conn: sqlite3.Connection,
    unreadable: list[tuple[str, str]] | None = None,
    hidden_junk: list[tuple[str, str]] | None = None,
) -> Iterator[StoredTicket]:
    """Every readable stored row, tombstones included, in ``(site, key)`` order.

    A row that cannot be read is skipped; its ``(site, key)`` is appended to ``unreadable`` when
    the caller passes one (the caller decides what to say about it, see ``readview.View``). A row
    that cannot be read but has ``hidden_at`` set is a damaged tombstone: it goes to ``hidden_junk``
    instead (silent, hidden like a healthy tombstone).
    """
    rows = conn.execute(
        f"SELECT CAST(site AS BLOB), CAST(key AS BLOB), {_COLUMNS.format(p='')} FROM tickets "
        "ORDER BY site, key"
    )
    for row in rows:
        site, key = ident_text(row[0]), ident_text(row[1])
        try:
            yield from_row(site, key, row[2:])
        except UnreadableRow as err:
            target = hidden_junk if err.hidden else unreadable
            if target is not None:
                target.append((site, key))


def load_member_rows(conn: sqlite3.Connection, board: str) -> list[tuple[str, str, Any]]:
    """``(site, key, row)`` of each member of ``board`` in ``(site, key)`` order, one query.

    ``row`` is the stored row in the order ``from_row`` reads, or None for a member with no
    ticket row (the caller decodes each with ``from_row``, so one bad row does not hide the rest).
    """
    out: list[tuple[str, str, Any]] = []
    for r in conn.execute(
        "SELECT CAST(m.site AS BLOB), CAST(m.key AS BLOB), CAST(t.key AS BLOB), "
        f"{_COLUMNS.format(p='t.')} "
        "FROM board_members m LEFT JOIN tickets t ON t.site = m.site AND t.key = m.key "
        "WHERE m.board = ? ORDER BY m.site, m.key",
        (board,),
    ):
        out.append((ident_text(r[0]), ident_text(r[1]), None if r[2] is None else r[3:]))
    return out
