"""The single ticket writer (docs/interface.md: Identifiers, Eligibility rules, refresh step 2).

Every mutation of the ``tickets``, ``aliases`` and ``board_members`` tables lives in this module
(a test greps the sources for any other); every function takes the ``Tx`` of ``Store.write()``, so
a ticket write, its member row and the caller's log line and outbox event commit or roll back
together. Nothing here calls ticketctl (the write lock is held).

Rules, in one place:

- **Canonical form.** A read becomes the fixed set of ticket fields (unknown fields dropped), each
  checked against the pinned ``ticket`` schema; text is cut to the schema's caps (cut, never
  rejected: a cut is deterministic and idempotent); ``labels``, ``incomplete`` and ``blocked.by``
  are sorted and unique; the JSON is ``sort_keys``, compact and ASCII-only (``ensure_ascii``), so
  NUL, bidi marks, control characters and lone surrogates are stored faithfully and safely. No
  Unicode normalization: ticket text is stored as ticketctl gave it. A field of the wrong type is
  *invalid*: it keeps its stored value, is added to ``incomplete`` and the row is ``degraded``.
  A field absent from a read was not read and keeps its stored value, like one named in
  ``incomplete``. The description is stored as a JSON string, cut to 8 KiB of UTF-8.
- **Newest read wins.** A read older than the row's ``read_at`` (a stored value after ``now``
  counts as ``now``; a read after ``now`` is stored as ``now``) changes nothing but the member row,
  ``last_seen`` and the alias bookkeeping. An equal time applies.
- **Hidden.** A read the current ``hidden.*`` lists hide replaces the row with a tombstone; it has
  ``labels`` only when they were known (unknown stays unknown: the next read fails closed again).
- **Stubs.** A read with ``stub=True`` or ``incomplete`` naming ``ticket`` changes nothing but
  ``incomplete`` and ``degraded``; a tombstone is left alone and ``gone_at`` is kept.
- **Caps.** A list above ticketctl's own limit is an invalid field, never cut.
- **Moved keys.** A read carrying ``requested_key`` merges the old key's rows into the canonical
  one and records one-hop aliases; a real key beats an alias.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from . import grammars, model, render
from .exitcodes import TqError
from .hiddenrules import NO_HIDDEN, HiddenRules
from .store import META_HIDDEN_HASH, Tx, format_ts

DESCRIPTION_MAX_BYTES = 8192
# ticketctl's own limits (v0.42.2 normalize.py: MAX_LABELS, MAX_LINKS, MAX_SPRINTS); a list above
# one is no read of ticketctl's, so it is an invalid field and is never cut
MAX_LABELS = 1000
MAX_BLOCKED_BY = 500
MAX_SPRINTS = 200
MAX_LIST = 100
MAX_JSON_TEXT = 1 << 20  # one ticket as ticketctl prints it
REQUESTED_KEYS_MAX = 20
_INT_MAX = 2**53

_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9:_.-]{1,128}")
_INCOMPLETE_NAME = re.compile(r"[a-z][a-z0-9_.]{0,63}")


class _Bad(Exception):
    """A value that does not fit its field (never escapes this module)."""


# -- field validators (each returns the cleaned value or raises _Bad) ------------------------------

Check = Callable[[Any], Any]


def _str(limit: int) -> Check:
    def check(v: Any) -> str:
        if not isinstance(v, str):
            raise _Bad
        return v[:limit]

    return check


def _int(minimum: int = 0) -> Check:
    def check(v: Any) -> int:
        if not isinstance(v, int) or isinstance(v, bool) or not minimum <= v <= _INT_MAX:
            raise _Bad
        return v

    return check


def _number(v: Any) -> int | float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise _Bad
    if isinstance(v, int):
        if abs(v) > _INT_MAX:
            raise _Bad
    elif not math.isfinite(v) or abs(v) > 1e15:
        raise _Bad
    return v


def _bool(v: Any) -> bool:
    if not isinstance(v, bool):
        raise _Bad
    return v


def _pattern(regex: re.Pattern[str], limit: int) -> Check:
    def check(v: Any) -> str:
        if not isinstance(v, str) or len(v) > limit or regex.fullmatch(v) is None:
            raise _Bad
        return v

    return check


def _date(v: Any) -> str:
    v = _pattern(_DATE, 10)(v)
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise _Bad from None
    return str(v)


def _ts(v: Any) -> str:
    v = _pattern(_TS, 20)(v)
    try:
        datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise _Bad from None
    return str(v)


def _key(v: Any) -> str:
    if not isinstance(v, str):
        raise _Bad
    try:
        return grammars.ticket_key(v)
    except TqError:
        raise _Bad from None


def _enum(*values: str) -> Check:
    def check(v: Any) -> str:
        if v not in values or not isinstance(v, str):
            raise _Bad
        return str(v)

    return check


def _opt(inner: Check) -> Check:
    return lambda v: None if v is None else inner(v)


def _obj(**specs: Check) -> Check:
    def check(v: Any) -> dict[str, Any]:
        if not isinstance(v, dict) or set(v) != set(specs):
            raise _Bad
        return {name: spec(v[name]) for name, spec in specs.items()}

    return check


def _list(inner: Check, cap: int, *, as_set: bool = False) -> Check:
    def check(v: Any) -> list[Any]:
        if not isinstance(v, list):
            raise _Bad
        if len(v) > cap:
            raise _Bad
        items = [inner(x) for x in v]
        if as_set:
            items = sorted(set(items))
        return items

    return check


def _url(v: Any) -> str:
    if not isinstance(v, str) or not v.startswith(("http://", "https://")):
        raise _Bad
    return v[:2048]


_ACCOUNT = _obj(
    account_id=_opt(_pattern(_ACCOUNT_ID, 128)),
    display_name=_str(256),
)
_PARENT = _obj(key=_key, type=_str(256), title=_opt(_str(4096)))

FIELD_CHECKS: dict[str, Check] = {
    "url": _url,
    "title": _str(4096),
    "type": _obj(name=_str(256), subtask=_bool),
    "status": _obj(name=_str(256), category=_enum("new", "indeterminate", "done")),
    "assignee": _opt(_ACCOUNT),
    "reporter": _opt(_ACCOUNT),
    "priority": _opt(_obj(name=_str(256), rank=_opt(_int(0)))),
    "estimate": _opt(_number),
    "sprints": _opt(
        _list(
            _obj(
                id=_int(0),
                name=_str(256),
                state=_enum("future", "active", "closed"),
                start=_opt(_ts),
                end=_opt(_ts),
            ),
            MAX_SPRINTS,
        )
    ),
    "parent": _opt(_PARENT),
    "epic": _opt(_PARENT),
    "labels": _list(_str(256), MAX_LABELS, as_set=True),
    "due_date": _opt(_date),
    "created": _opt(_ts),
    "updated": _opt(_ts),
    "blocked": _obj(value=_opt(_bool), by=_list(_key, MAX_BLOCKED_BY, as_set=True)),
}


def cut_utf8(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` UTF-8 bytes on a character boundary (idempotent)."""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return text
    raw = raw[:limit]
    for _ in range(4):
        try:
            return raw.decode("utf-8", "surrogatepass")
        except UnicodeDecodeError:
            raw = raw[:-1]
    raise AssertionError("unreachable")  # pragma: no cover


def _dumps(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


# -- the canonical read -----------------------------------------------------------------------


@dataclass(frozen=True)
class CanonicalRead:
    """One read of a ticket in canonical form (no storage involved)."""

    site: str
    key: str
    fields: dict[str, Any]  # the valid known fields the read carried (without ``incomplete``)
    incomplete: list[str]  # the read's own list, sorted and unique
    invalid: list[str] = field(default_factory=list)  # fields that had the wrong shape
    has_description: bool = False
    description: str | None = None
    # every label string the read carried (cut to 256), even when ``labels`` is invalid: ``hidden``
    # is evaluated on these too. Empty when the list is over its cap (``labels_over_cap``): that
    # list is never evaluated (bounded work); the writer fails closed when ``hidden.labels`` is set.
    seen_labels: tuple[str, ...] = ()
    labels_over_cap: bool = False

    @property
    def degraded(self) -> bool:
        return bool(self.invalid)

    def json(self) -> str:
        """The canonical stored JSON of this read alone (``incomplete`` includes invalid fields)."""
        doc = dict(self.fields)
        doc["site"], doc["key"] = self.site, self.key
        doc["incomplete"] = sorted(set(self.incomplete) | set(self.invalid))
        return _dumps(doc)


def _lower_failed(message: str) -> TqError:
    return TqError("lower_failed", render.sanitize_line(message, max_chars=200))


def canonicalize(raw: Mapping[str, Any]) -> CanonicalRead:
    """Validate and normalize one ticket read (``TqError`` only for a bad ``key`` or ``site``)."""
    if not isinstance(raw, Mapping):
        raise _lower_failed("a ticket read is not an object")
    try:
        site = grammars.site_name(raw.get("site"), "the ticket site")  # type: ignore[arg-type]
        key = grammars.ticket_key(raw.get("key"), "the ticket key")  # type: ignore[arg-type]
    except TqError as exc:
        raise _lower_failed(f"a ticket read has a bad site or key: {exc.message}") from None
    fields: dict[str, Any] = {}
    invalid: list[str] = []
    for name, check in FIELD_CHECKS.items():
        if name not in raw:
            continue
        try:
            fields[name] = check(raw[name])
        except _Bad:
            invalid.append(name)
    incomplete: list[str] = []
    value = raw.get("incomplete", [])
    if isinstance(value, list):
        incomplete = sorted(
            {v for v in value if isinstance(v, str) and _INCOMPLETE_NAME.fullmatch(v)}
        )[:MAX_LIST]
    elif "incomplete" in raw:
        invalid.append("incomplete")
    seen_labels: tuple[str, ...] = ()
    labels_over_cap = False
    if isinstance(raw.get("labels"), list):
        if len(raw["labels"]) > MAX_LABELS:
            labels_over_cap = True  # never walked: at most MAX_LABELS elements are ever processed
        else:
            seen_labels = tuple(sorted({v[:256] for v in raw["labels"] if isinstance(v, str)}))
    has_description = "description" in raw
    description: str | None = None
    if has_description:
        desc = raw["description"]
        if desc is None or isinstance(desc, str):
            description = None if desc is None else cut_utf8(desc, DESCRIPTION_MAX_BYTES)
        else:
            has_description = False
            invalid.append("description")
    return CanonicalRead(
        site,
        key,
        fields,
        incomplete,
        sorted(set(invalid)),
        has_description,
        description,
        seen_labels,
        labels_over_cap,
    )


def parse_ticket_json(text: str) -> dict[str, Any]:
    """Parse one ticket object from ticketctl: no duplicate keys or NaN, bounded size and depth."""
    if len(text) > MAX_JSON_TEXT:
        raise _lower_failed("a ticket is larger than the size cap")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in items:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    def constant(_name: str) -> Any:
        raise ValueError("not a JSON number")

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):
        raise _lower_failed("a ticket is not valid JSON (duplicate key, NaN or too deep)") from None
    if not isinstance(value, dict):
        raise _lower_failed("a ticket read is not an object")
    return value


# -- results ------------------------------------------------------------------------------


@dataclass
class WriteResult:
    site: str
    key: str  # the canonical key
    applied: bool = False  # the read changed the stored row
    tombstoned: bool = False  # the stored row is (now) a tombstone
    rekeyed_from: str | None = None
    ended_claims: list[dict[str, Any]] = field(default_factory=list)  # for post-release records


def _now_ts(tx: Tx) -> str:
    return format_ts(tx.store.now)


def _read_ts(tx: Tx, read_at: datetime) -> str:
    if read_at.tzinfo is None:
        raise ValueError("read_at must be timezone-aware")
    return min(format_ts(read_at), _now_ts(tx))  # a read from the future is stored as now


def _state(fields: Mapping[str, Any], gone_at: str | None) -> str:
    if gone_at is not None:
        return "gone"
    status = fields.get("status")
    if isinstance(status, dict) and status.get("category") == "done":
        return "done"
    return "open"


# -- members ----------------------------------------------------------------------------------


def upsert_member(tx: Tx, site: str, key: str, board: str, seen: str) -> None:
    tx.conn.execute(
        "INSERT INTO board_members (site, key, board, first_seen, last_seen) VALUES (?,?,?,?,?) "
        "ON CONFLICT(site, key, board) DO UPDATE SET "
        "first_seen = min(first_seen, excluded.first_seen), "
        "last_seen = max(last_seen, excluded.last_seen)",
        (site, key, board, seen, seen),
    )


def delete_members(
    tx: Tx, board: str, *, site: str | None = None, keys: Iterable[str] | None = None
) -> int:
    """Delete a board's member rows (all, or those of ``site`` and ``keys``); returns the count."""
    total = 0
    if keys is None:
        sql, args = "DELETE FROM board_members WHERE board = ?", [board]
        if site is not None:
            sql += " AND site = ?"
            args.append(site)
        return tx.conn.execute(sql, args).rowcount
    if site is None:
        raise ValueError("keys need a site")
    for key in keys:
        total += tx.conn.execute(
            "DELETE FROM board_members WHERE board = ? AND site = ? AND key = ?",
            (board, site, key),
        ).rowcount
    return total


def delete_tickets(tx: Tx, site: str, keys: Iterable[str]) -> int:
    """Delete ticket rows with their member rows (prune); the caller decided they may go.

    This checks nothing: the caller (``prune``) must first make sure no claim, pin, live skip or
    ``ticket_state`` row names the key, and delete the aliases that now point nowhere with
    ``prune_aliases``.
    """
    total = 0
    for key in keys:
        tx.conn.execute("DELETE FROM board_members WHERE site = ? AND key = ?", (site, key))
        total += tx.conn.execute(
            "DELETE FROM tickets WHERE site = ? AND key = ?", (site, key)
        ).rowcount
    return total


class MemberRow(NamedTuple):
    """A ``board_members`` row; ``rowid`` names it when a column is not UTF-8 (D-35)."""

    site: str
    key: str
    board: str
    rowid: int


def foreign_members(
    conn: sqlite3.Connection, enabled: Collection[str], limit: int
) -> list[MemberRow]:
    """Up to ``limit`` member rows of a board not in ``enabled``."""
    marks = ",".join("?" * len(enabled))
    rows = conn.execute(
        "SELECT site, key, board, rowid FROM board_members "
        f"WHERE board NOT IN ({marks}) ORDER BY site, key, board LIMIT ?",  # noqa: S608
        [*sorted(enabled), limit],
    )
    return [MemberRow(*r) for r in rows]


def orphan_members(conn: sqlite3.Connection, limit: int) -> list[MemberRow]:
    """Up to ``limit`` member rows whose ticket row is gone."""
    rows = conn.execute(
        "SELECT site, key, board, rowid FROM board_members m WHERE NOT EXISTS "
        "(SELECT 1 FROM tickets t WHERE t.site = m.site AND t.key = m.key) "
        "ORDER BY site, key, board LIMIT ?",
        (limit,),
    )
    return [MemberRow(*r) for r in rows]


def delete_member_rows(tx: Tx, rows: Iterable[MemberRow]) -> int:
    """Delete exactly these member rows (prune); returns the count.

    By ``rowid``: a row whose ``site``, ``key`` or ``board`` is not UTF-8 has no name to match.
    """
    total = 0
    for row in rows:
        total += tx.conn.execute("DELETE FROM board_members WHERE rowid = ?", (row.rowid,)).rowcount
    return total


def delete_unnamable_rows(tx: Tx, raw_site: bytes, raw_key: bytes) -> None:
    """Delete a ticket row whose ``site`` or ``key`` is not UTF-8, and what hangs on it (prune).

    Matched by the stored bytes, since no string names the row.
    """
    for table in ("board_members", "tickets", "ticket_state"):
        tx.conn.execute(
            f"DELETE FROM {table} WHERE CAST(site AS BLOB) = ? AND CAST(key AS BLOB) = ?",  # noqa: S608
            (raw_site, raw_key),
        )


def prune_aliases(tx: Tx) -> int:
    """Delete aliases whose target row is gone."""
    return tx.conn.execute(
        "DELETE FROM aliases WHERE NOT EXISTS "
        "(SELECT 1 FROM tickets t WHERE t.site = aliases.site AND t.key = aliases.key)"
    ).rowcount


# -- aliases ----------------------------------------------------------------------------------


def resolve_key(conn: sqlite3.Connection, site: str, key: str) -> str:
    """The canonical key for input ``key``: a real row wins, else one alias lookup, else itself."""
    key = key.upper()
    if conn.execute("SELECT 1 FROM tickets WHERE site = ? AND key = ?", (site, key)).fetchone():
        return key
    row = conn.execute(
        "SELECT key FROM aliases WHERE site = ? AND alias_key = ?", (site, key)
    ).fetchone()
    return key if row is None else str(row[0])


def requested_keys(conn: sqlite3.Connection, site: str, key: str) -> list[str]:
    """The ticket's aliases, the newest 20 (by insertion), sorted."""
    rows = conn.execute(
        "SELECT alias_key FROM aliases WHERE site = ? AND key = ? ORDER BY rowid DESC LIMIT ?",
        (site, key, REQUESTED_KEYS_MAX),
    )
    # an alias that is not UTF-8 names nothing and is never shown (D-35)
    return sorted(str(r[0]) for r in rows if not model.is_undecodable(r[0]))


def _merge_claims(tx: Tx, site: str, old: str, new: str, now: str, res: WriteResult) -> None:
    c = tx.conn
    cols = "claimed_key, holder, labels_json, claimed_at, renewed_at, expires_at, ttl_s"
    o = c.execute(f"SELECT {cols} FROM claims WHERE site=? AND key=?", (site, old)).fetchone()
    if o is None:
        return
    n = c.execute(f"SELECT {cols} FROM claims WHERE site=? AND key=?", (site, new)).fetchone()

    def ended(key: str, row: sqlite3.Row | tuple[Any, ...], reason: str) -> None:
        res.ended_claims.append(
            {
                "site": site,
                "key": key,
                "holder": row[1],
                "labels": json.loads(row[2]),
                "claimed_at": row[3],
                "expires_at": row[5],
                "reason": reason,
            }
        )

    if n is None:
        c.execute("UPDATE claims SET key = ? WHERE site = ? AND key = ?", (new, site, old))
    elif n[5] > now or o[5] <= now:  # the canonical claim is live, or neither is
        ended(old, o, "merged" if o[5] > now else "lapsed")
        c.execute("DELETE FROM claims WHERE site = ? AND key = ?", (site, old))
    else:  # only the old claim is live: it moves
        ended(new, n, "lapsed")
        c.execute("DELETE FROM claims WHERE site = ? AND key = ?", (site, new))
        c.execute("UPDATE claims SET key = ? WHERE site = ? AND key = ?", (new, site, old))


def _merge_pins(tx: Tx, site: str, old: str, new: str) -> None:
    c = tx.conn
    cols = "pin_position, created_at, expires_at"
    o = c.execute(f"SELECT {cols} FROM pins WHERE site=? AND key=?", (site, old)).fetchone()
    if o is None:
        return
    n = c.execute(f"SELECT {cols} FROM pins WHERE site=? AND key=?", (site, new)).fetchone()
    if n is None:
        c.execute("UPDATE pins SET key = ? WHERE site = ? AND key = ?", (new, site, old))
        return
    expires = None if o[2] is None or n[2] is None else max(o[2], n[2])  # null is latest
    c.execute(
        "UPDATE pins SET pin_position = ?, created_at = ?, expires_at = ? "
        "WHERE site = ? AND key = ?",
        (min(o[0], n[0]), min(o[1], n[1]), expires, site, new),
    )
    c.execute("DELETE FROM pins WHERE site = ? AND key = ?", (site, old))
    ordered = c.execute(
        "SELECT site, key FROM pins ORDER BY pin_position, created_at, site, key"
    ).fetchall()
    for index, (s, k) in enumerate(ordered, 1):
        c.execute("UPDATE pins SET pin_position = ? WHERE site = ? AND key = ?", (index, s, k))


def _skip_rank(row: Sequence[Any]) -> tuple[int, int, str]:
    # lower wins: untimed beats timed, auto beats human, else the later ``until``
    until = row[2]
    later = "" if until is None else "".join(chr(0x10FFFF - ord(ch)) for ch in until)
    return (0 if until is None else 1, 0 if row[0] == "auto" else 1, later)


def _merge_skips(tx: Tx, site: str, old: str, new: str) -> None:
    c = tx.conn
    cols = 'source, reason, "until", created_at, actor'
    o = c.execute(f"SELECT {cols} FROM skips WHERE site=? AND key=?", (site, old)).fetchone()
    if o is None:
        return
    n = c.execute(f"SELECT {cols} FROM skips WHERE site=? AND key=?", (site, new)).fetchone()
    if n is None:
        c.execute("UPDATE skips SET key = ? WHERE site = ? AND key = ?", (new, site, old))
        return
    if _skip_rank(o) < _skip_rank(n):
        c.execute(
            'UPDATE skips SET source=?, reason=?, "until"=?, created_at=?, actor=? '
            "WHERE site=? AND key=?",
            (*o, site, new),
        )
    c.execute("DELETE FROM skips WHERE site = ? AND key = ?", (site, old))


def _merge_state_and_members(tx: Tx, site: str, old: str, new: str) -> None:
    c = tx.conn
    o = c.execute(
        "SELECT consecutive_failures, last_failure_at FROM ticket_state WHERE site=? AND key=?",
        (site, old),
    ).fetchone()
    if o is not None:
        n = c.execute(
            "SELECT consecutive_failures, last_failure_at FROM ticket_state WHERE site=? AND key=?",
            (site, new),
        ).fetchone()
        if n is None:
            c.execute("UPDATE ticket_state SET key=? WHERE site=? AND key=?", (new, site, old))
        else:
            last = max((x for x in (o[1], n[1]) if x is not None), default=None)
            c.execute(
                "UPDATE ticket_state SET consecutive_failures=?, last_failure_at=? "
                "WHERE site=? AND key=?",
                (max(o[0], n[0]), last, site, new),
            )
            c.execute("DELETE FROM ticket_state WHERE site=? AND key=?", (site, old))
    for board, first, last in c.execute(
        "SELECT board, first_seen, last_seen FROM board_members WHERE site=? AND key=?",
        (site, old),
    ).fetchall():
        c.execute(
            "DELETE FROM board_members WHERE site=? AND key=? AND board=?", (site, old, board)
        )
        c.execute(
            "INSERT INTO board_members (site, key, board, first_seen, last_seen) "
            "VALUES (?,?,?,?,?) ON CONFLICT(site, key, board) DO UPDATE SET "
            "first_seen = min(first_seen, excluded.first_seen), "
            "last_seen = max(last_seen, excluded.last_seen)",
            (site, new, board, first, last),
        )


def _move(tx: Tx, site: str, key: str, requested: str | None, res: WriteResult) -> None:
    """Record the move ``requested`` -> ``key``: merge rows, repoint and record the alias."""
    c = tx.conn
    c.execute("DELETE FROM aliases WHERE site = ? AND alias_key = ?", (site, key))  # real wins
    if requested is None or requested == key:
        return
    old_row = c.execute(
        "SELECT first_seen, last_seen FROM tickets WHERE site = ? AND key = ?", (site, requested)
    ).fetchone()
    if old_row is not None:
        has_new = c.execute(
            "SELECT 1 FROM tickets WHERE site = ? AND key = ?", (site, key)
        ).fetchone()
        if has_new is None:
            text = c.execute(
                f"SELECT {model.TICKET_BLOB_SQL} FROM tickets WHERE site = ? AND key = ?",
                (site, requested),
            ).fetchone()[0]
            try:
                doc = model.decode_fields(text, site, requested)
            except model.UnreadableRow:
                # nothing to carry over from a row that cannot be read: the move keeps its other
                # rows and the new key is written whole by the read that follows (D-34)
                c.execute("DELETE FROM tickets WHERE site = ? AND key = ?", (site, requested))
                doc = None
            if doc is not None:
                doc["key"] = (
                    key  # the stored JSON names the canonical key, also if a stale read follows
                )
                c.execute(
                    "UPDATE tickets SET key = ?, ticket_json = ? WHERE site = ? AND key = ?",
                    (key, _dumps(doc), site, requested),
                )
                res.rekeyed_from = requested
        else:
            c.execute(
                "UPDATE tickets SET first_seen = min(first_seen, ?), last_seen = max(last_seen, ?)"
                " WHERE site = ? AND key = ?",
                (old_row[0], old_row[1], site, key),
            )
            c.execute("DELETE FROM tickets WHERE site = ? AND key = ?", (site, requested))
    # the old key's claim, pin, skip, state and members move even when its ticket row is gone
    _merge_claims(tx, site, requested, key, _now_ts(tx), res)
    _merge_pins(tx, site, requested, key)
    _merge_skips(tx, site, requested, key)
    _merge_state_and_members(tx, site, requested, key)
    c.execute("UPDATE aliases SET key = ? WHERE site = ? AND key = ?", (key, site, requested))
    c.execute("DELETE FROM aliases WHERE site = ? AND alias_key = ?", (site, requested))
    c.execute("INSERT INTO aliases (site, alias_key, key) VALUES (?, ?, ?)", (site, requested, key))


# -- the writer -------------------------------------------------------------------------------


def _tombstone(
    tx: Tx,
    site: str,
    key: str,
    labels: list[str] | None,
    read_at: str,
    hidden_at: str,
    existing: bool,
    *,
    keep_state: bool = False,
) -> None:
    """Store a tombstone; ``labels`` None (unknown) stores no ``labels`` key, so unknown stays
    unknown; ``keep_state`` (the sweep, which is not a read) keeps ``gone_at`` and ``state_since``.
    """
    doc: dict[str, Any] = {"site": site, "key": key}
    if labels is not None:
        doc["labels"] = labels
    fields = _dumps(doc)
    c = tx.conn
    if existing:
        c.execute(
            "UPDATE tickets SET ticket_json=?, description=NULL, description_read_at=NULL, "
            "degraded=0, read_at=?, hidden_at=?, updated_remote=NULL, "
            "gone_at=CASE WHEN ? THEN gone_at ELSE NULL END, "
            "state_since=CASE WHEN ? THEN state_since ELSE NULL END, "
            "last_seen=max(last_seen, ?) WHERE site=? AND key=?",
            (fields, read_at, hidden_at, int(keep_state), int(keep_state), read_at, site, key),
        )
    else:
        c.execute(
            "INSERT INTO tickets (site, key, ticket_json, degraded, read_at, hidden_at, "
            "first_seen, last_seen) VALUES (?,?,?,0,?,?,?,?)",
            (site, key, fields, read_at, hidden_at, read_at, read_at),
        )
    c.execute("UPDATE skips SET reason = NULL WHERE site = ? AND key = ?", (site, key))


def write_ticket(
    tx: Tx,
    raw: Mapping[str, Any],
    *,
    read_at: datetime,
    hidden: HiddenRules = NO_HIDDEN,
    board: str | None = None,
    requested_key: str | None = None,
    stub: bool = False,
) -> WriteResult:
    """Store one read of a ticket (search page, ``get``, claim read, TUI ``r``, a moved key).

    ``read_at`` is when the read was issued; ``hidden`` the current config's lists; ``board`` the
    board whose member row to upsert; ``requested_key`` the key the read was asked under when
    ``get`` reported a different canonical key; ``stub`` a ticket ticketctl could not parse (it
    changes nothing but ``incomplete`` and ``degraded``, and leaves a tombstone alone). A read
    whose ``incomplete`` names ``ticket`` is a stub as well (ticketctl's own marker); ``stub=True``
    forces it for a caller that knows better.
    """
    read = canonicalize(raw)
    site, key = read.site, read.key
    stub = stub or "ticket" in read.incomplete  # ticketctl names a stub's `ticket` in incomplete
    requested: str | None = None
    if requested_key is not None:
        try:
            requested = grammars.ticket_key(requested_key, "the requested key")
        except TqError:
            raise _lower_failed("a ticket read has a bad requested key") from None
    ts = _read_ts(tx, read_at)
    now = _now_ts(tx)
    res = WriteResult(site, key)
    _move(tx, site, key, requested, res)
    if board is not None:
        upsert_member(tx, site, key, board, ts)

    stored = tx.conn.execute(
        "SELECT 1 FROM tickets WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    old = None
    if stored is not None:
        try:
            old = model.load_ticket(tx.conn, site, key)
        except model.UnreadableRow:
            old = None  # a row nothing can read is rewritten whole by this read (D-34)
    if old is not None:
        if ts < min(old.read_at, now):
            tx.conn.execute(
                "UPDATE tickets SET last_seen = max(last_seen, ?) WHERE site = ? AND key = ?",
                (ts, site, key),
            )
            res.tombstoned = old.tombstone
            return res
        if stub and old.tombstone:  # nothing to keep on a tombstone: it stays as it is
            tx.conn.execute(
                "UPDATE tickets SET last_seen = max(last_seen, ?) WHERE site = ? AND key = ?",
                (ts, site, key),
            )
            res.tombstoned = True
            return res
    old_fields = old.fields if old is not None else {}

    incomplete = sorted(set(read.incomplete) | set(read.invalid))
    kept = set(read.invalid) | set(read.incomplete) | (set(FIELD_CHECKS) - set(read.fields))
    if stub:
        kept = set(FIELD_CHECKS) | {"description"}
    fields: dict[str, Any] = {}
    for name in FIELD_CHECKS:
        if name in kept:
            if name in old_fields:
                fields[name] = old_fields[name]
        elif name in read.fields:
            fields[name] = read.fields[name]

    # hidden: on the labels this read carries, or, when it did not read them, the stored ones
    labels_unknown = "labels" in kept and "labels" not in fields
    labels: list[str] = list(fields.get("labels", []))
    # also every label string this read carried, even from a list that is invalid or over its cap
    evidence = sorted(set(labels) | set(read.seen_labels))
    # an over-cap list is not evaluated: with ``hidden.labels`` the row fails closed (R8), without
    # it nothing depends on labels and the stored value is kept
    labels_unknown = labels_unknown or (bool(hidden.labels) and read.labels_over_cap)
    fail_closed = bool(hidden.labels) and labels_unknown
    if fail_closed or hidden.hides(key, evidence):
        res.tombstoned = True
        res.applied = True
        existing_hidden = old.hidden_at if old is not None and old.tombstone else None
        _tombstone(
            tx,
            site,
            key,
            None if labels_unknown else labels,  # unknown stays unknown on a later read
            ts,
            existing_hidden or ts,
            stored is not None,
        )
        return res

    fields["site"], fields["key"], fields["incomplete"] = site, key, incomplete
    degraded = stub or read.degraded
    # a read that returns the ticket clears gone; a stub is not such a read
    gone_at = old.gone_at if stub and old is not None else None
    prior = _state(old_fields, old.gone_at if old else None) if old and not old.tombstone else None
    state = _state(fields, gone_at)
    if prior == state:
        state_since = old.state_since if old else None
    else:
        state_since = None if state == "open" else ts
    description, description_at = (
        (old.description, old.description_read_at) if old else (None, None)
    )
    if not stub and read.has_description and "description" not in kept:
        description, description_at = read.description, ts
    description_col = None if description is None else _dumps(description)
    read_col = old.read_at if (stub and old is not None and not old.tombstone) else ts
    updated_remote = fields.get("updated")
    c = tx.conn
    if stored is None:
        c.execute(
            "INSERT INTO tickets (site, key, ticket_json, description, description_read_at, "
            "degraded, read_at, gone_at, hidden_at, state_since, first_seen, last_seen, "
            "updated_remote) VALUES (?,?,?,?,?,?,?,NULL,NULL,?,?,?,?)",
            (
                site,
                key,
                _dumps(fields),
                description_col,
                description_at,
                int(degraded),
                read_col,
                state_since,
                ts,
                ts,
                updated_remote,
            ),
        )
    else:
        c.execute(
            "UPDATE tickets SET ticket_json=?, description=?, description_read_at=?, degraded=?, "
            "read_at=?, gone_at=?, hidden_at=NULL, state_since=?, updated_remote=?, "
            "last_seen=max(last_seen, ?) WHERE site=? AND key=?",
            (
                _dumps(fields),
                description_col,
                description_at,
                int(degraded),
                read_col,
                gone_at,
                state_since,
                updated_remote,
                ts,
                site,
                key,
            ),
        )
    res.applied = True
    return res


def mark_gone(tx: Tx, site: str, key: str, *, read_at: datetime) -> WriteResult:
    """A ``get`` reported the ticket not found: set ``gone_at`` (subject to newest read wins).

    Nothing is stored for a ticket with no row (there is nothing to mark) and a tombstone has no
    other field, so it is left alone.
    """
    ts = _read_ts(tx, read_at)
    res = WriteResult(site, key)
    try:
        old = model.load_ticket(tx.conn, site, key)
    except model.UnreadableRow:
        return res  # nothing to mark on a row that cannot be read; a read of the ticket heals it
    if old is None or old.tombstone or ts < min(old.read_at, _now_ts(tx)):
        return res
    gone_at = old.gone_at or ts
    since = old.state_since if old.gone_at else ts
    tx.conn.execute(
        "UPDATE tickets SET gone_at=?, state_since=?, read_at=?, last_seen=max(last_seen, ?) "
        "WHERE site=? AND key=?",
        (gone_at, since, ts, ts, site, key),
    )
    res.applied = True
    return res


def sweep_hidden(tx: Tx, hidden: HiddenRules) -> list[tuple[str, str]]:
    """Tombstone every stored row the current lists hide, when their digest changed.

    Returns the ``(site, key)`` pairs tombstoned (the caller deletes the re-rank results naming
    them); the new digest is stored in meta ``hidden.hash``. A tombstone keeps its ``read_at``.
    """
    digest = hidden.digest()
    stored = tx.get_meta(META_HIDDEN_HASH)
    if stored == digest or (stored is None and digest == NO_HIDDEN.digest()):
        return []  # unchanged; or never recorded with empty lists, which no row can fail
    now = _now_ts(tx)
    done: list[tuple[str, str]] = []
    rows = tx.conn.execute(
        f"SELECT CAST(site AS BLOB), CAST(key AS BLOB), {model.TICKET_BLOB_SQL}, read_at "
        "FROM tickets "
        "WHERE hidden_at IS NULL ORDER BY site, key"
    ).fetchall()
    for raw_site, raw_key, text, read_at in rows:
        try:
            site, key = bytes(raw_site).decode("utf-8"), bytes(raw_key).decode("utf-8")
        except UnicodeDecodeError:
            continue  # no key names this row: it is unreadable and nothing can show it (D-34)
        try:
            fields = model.decode_fields(text, site, key)
            unknown = "labels" not in fields
            labels = list(fields.get("labels", []))
        except (ValueError, TypeError):  # a damaged row fails closed (D-34)
            _tombstone(tx, site, key, None, read_at, now, True, keep_state=True)
            done.append((site, key))
            continue
        if (unknown and bool(hidden.labels)) or hidden.hides(key, labels):
            _tombstone(
                tx, site, key, None if unknown else labels, read_at, now, True, keep_state=True
            )
            done.append((site, key))
    tx.set_meta(META_HIDDEN_HASH, digest)
    return done
