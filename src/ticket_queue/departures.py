"""Departure re-reads (docs/interface.md, refresh, step 3; issue #19).

A search only returns what still matches the board, so a ticket that left the pool (done, moved,
deleted, reassigned) is caught by re-reading the tickets that matter with ``ticketctl get``:

* ``reread_keys`` (read-only store access, no ticketctl) computes the set for one board: every
  claimed or live-pinned ticket the board owns; with ``unowned_claims`` (the first selected board
  of the site) also every claimed ticket of the site that no enabled board owns; and the 100
  tickets the board owns that pass every rule, first by deterministic score with the tie-breaks of
  Ordering. Stored rows are overlaid with the fetched tickets, and ownership is computed with the
  fetched member rows (the full rebuild's removals included), so the set is what the commit will
  store.
* ``reread`` (the fetch phase: ticketctl, no store) reads the keys in batches of 50 and maps each
  key on its own: a ticket, ``not_found`` (gone), or unchecked (any other per-key error, a key the
  answer does not mention, a conflicting answer). An exit 10 or 12 with ``details.errors`` is read
  per key the same way; a single-key batch's own error envelope is that key's error; any other
  failure marks the whole batch unchecked. A failed re-read never fails the refresh.
* ``apply`` (the commit phase: store, no ticketctl) stores the results through the single writer.
  It never adds or removes a member row.

ticketctl's answer is untrusted: a key it names that was not asked for is ignored, nothing it
prints is echoed, and the number of entries looked at is bounded.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Any

from . import accounts, gateway, grammars, model, ticketstore
from .config_model import Board, Ticketctl
from .exitcodes import TqError
from .fetch import FIELDS, MAX_TOTAL_BYTES, FetchedTicket, FetchResult
from .hiddenrules import HiddenRules
from .model import StoredTicket
from .ordering import Candidate, make_candidate, rank
from .query.sort import ident_key
from .rules import RuleInputs, StoreFacts, is_live
from .scoring import ScoreSettings
from .store import Tx, format_ts

BATCH_SIZE = 50
TOP_CANDIDATES = 100
GET_FIELDS = FIELDS + ",description"
MAX_ENTRIES = 1000  # entries of one answer's lists that are looked at
DEADLINE_S = 600.0  # wall-clock bound of all of one board's re-reads
_PER_KEY_EXITS = (10, 12)

_TICKET = "ticket"
_GONE = "gone"
_UNCHECKED = "unchecked"


# --- the set ----------------------------------------------------------------------------


def _overlay(old: StoredTicket | None, item: FetchedTicket) -> StoredTicket | None:
    """The row as the commit will have stored this fetched ticket (an approximation of the
    writer: a stub or an unreadable ticket keeps the old row). Only the choice of keys depends on
    it; ``apply`` stores through the real writer."""
    try:
        read = ticketstore.canonicalize(item.raw)
    except TqError:
        return old
    if "ticket" in read.incomplete:
        return old
    fields: dict[str, Any] = {} if old is None or old.tombstone else dict(old.fields)
    fields.update(read.fields)
    fields["site"], fields["key"] = read.site, read.key
    fields["incomplete"] = sorted(set(read.incomplete) | set(read.invalid))
    stamp = format_ts(item.read_at)
    return StoredTicket(
        site=read.site,
        key=read.key,
        fields=fields,
        description=old.description if old else None,
        description_read_at=old.description_read_at if old else None,
        degraded=read.degraded,
        read_at=stamp,
        gone_at=None,
        hidden_at=None,
        state_since=old.state_since if old else None,
        first_seen=old.first_seen if old else stamp,
        last_seen=stamp,
        updated_remote=old.updated_remote if old else None,
    )


def _owners(
    conn: sqlite3.Connection,
    site: str,
    order: Sequence[str],
    board: str,
    fetched: FetchResult,
) -> dict[str, str]:
    """Key to owner board (the first enabled board in config order with a member row) after this
    board's fetch is applied. A key no enabled board has is absent."""
    rank_of = {name: i for i, name in enumerate(order)}
    seen = {t.key for t in fetched.tickets}
    members: dict[str, set[str]] = {}
    for key, name in conn.execute("SELECT key, board FROM board_members WHERE site = ?", (site,)):
        if name not in rank_of:
            continue
        if name == board and fetched.completes_full_rebuild and key not in seen:
            continue  # step 4 removes it
        members.setdefault(key, set()).add(name)
    if board in rank_of:
        for key in seen:
            members.setdefault(key, set()).add(board)
    return {key: min(names, key=rank_of.__getitem__) for key, names in members.items()}


def _live_keys(conn: sqlite3.Connection, table: str, site: str, now: datetime) -> set[str]:
    sql = f"SELECT key, expires_at FROM {table} WHERE site = ?"  # fixed table name, no input
    return {key for key, end in conn.execute(sql, (site,)) if is_live(end, now)}


def reread_keys(
    conn: sqlite3.Connection,
    *,
    board: str,
    boards: Mapping[str, Board],
    fetched: FetchResult,
    hidden: HiddenRules,
    now: datetime,
    unowned_claims: bool = False,
) -> list[str]:
    """The keys of ``fetched.site`` to re-read for ``board`` (see the module docstring), in key
    order. ``boards`` is the config's boards in config order; a disabled board owns nothing."""
    site = fetched.site
    enabled = [name for name, b in boards.items() if b.enabled]
    if board not in boards or not boards[board].enabled:
        return []
    owners = _owners(conn, site, enabled, board, fetched)
    mine = {key for key, owner in owners.items() if owner == board}
    claim_rows = conn.execute(
        "SELECT key, expires_at FROM claims WHERE site = ?", (site,)
    ).fetchall()
    claimed = {key for key, _end in claim_rows}
    live_claims = {key for key, end in claim_rows if is_live(end, now)}
    pinned = _live_keys(conn, "pins", site, now)
    skipped = {
        key
        for key, until in conn.execute('SELECT key, "until" FROM skips WHERE site = ?', (site,))
        if is_live(until, now)
    }
    chosen = {key for key in mine if key in claimed or key in pinned}
    if unowned_claims:
        chosen |= {key for key in claimed if key not in owners}

    by_key = {t.key: t for t in fetched.tickets}
    account_id = accounts.account_id(conn, site)
    inputs = RuleInputs.for_board(boards[board], hidden, account_id)
    settings = ScoreSettings.from_board(boards[board])
    candidates: list[Candidate] = []
    for key in sorted(mine):
        old = model.load_ticket(conn, site, key)
        row = _overlay(old, by_key[key]) if key in by_key else old
        if row is None or row.tombstone:
            continue
        facts = StoreFacts(claimed=key in live_claims, skipped=key in skipped, pinned=key in pinned)
        candidates.append(
            make_candidate(
                row, board=board, inputs=inputs, facts=facts, settings=settings,
                account_id=account_id, now=now,
            )
        )  # fmt: skip
    top = [r.candidate.ticket.key for r in rank(candidates) if r.position is not None]
    chosen |= set(top[:TOP_CANDIDATES])
    return sorted(chosen, key=lambda k: ident_key((site, k)))


# --- the re-read (fetch phase) -------------------------------------------------------------------


@dataclass(frozen=True)
class RereadTicket:
    """A ticket ``get`` returned for ``key`` (the key asked for; ``raw['key']`` may differ when
    the ticket moved, and ``requested_key`` is then ``key``)."""

    site: str
    key: str
    raw: dict[str, Any]
    read_at: datetime
    requested_key: str | None = None


@dataclass(frozen=True)
class GoneKey:
    site: str
    key: str
    read_at: datetime


@dataclass(frozen=True)
class DepartureResult:
    tickets: tuple[RereadTicket, ...] = ()
    gone: tuple[GoneKey, ...] = ()
    unchecked: int = 0
    calls: int = 0

    @property
    def checked(self) -> int:
        return len(self.tickets) + len(self.gone)


Outcome = tuple[str, Any]


def _entries(value: Any) -> list[Any]:
    return list(islice(value, MAX_ENTRIES)) if isinstance(value, list) else []


def _batch_outcomes(site: str, asked: Sequence[str], res: gateway.ToolResult) -> dict[str, Outcome]:
    """The outcome of every key of one batch that the answer settles; a key missing from the
    result (or settled two ways) is unchecked."""
    data = res.data
    tickets: list[Any] = []
    errors: list[Any] = []
    error = res.error
    if res.returncode == 0 and error is None and data is not None:
        raw_tickets, raw_errors = data.get("tickets"), data.get("errors")
        if not isinstance(raw_tickets, list) or not isinstance(raw_errors, list):
            return {}
        tickets, errors = _entries(raw_tickets), _entries(raw_errors)
    elif res.returncode in _PER_KEY_EXITS and error is not None:
        details = error.get("details")
        listed = details.get("errors") if isinstance(details, dict) else None
        if isinstance(listed, list):
            errors = _entries(listed)
        elif len(asked) == 1 and error.get("key") == asked[0]:
            errors = [{"key": asked[0], "error": error}]  # a single key's own envelope
        else:
            return {}
    else:
        return {}

    wanted = set(asked)
    out: dict[str, Outcome] = {}
    conflicted: set[str] = set()

    def put(key: str, value: Outcome) -> None:
        if key in out and out[key] != value:
            conflicted.add(key)
        out[key] = value

    for raw in tickets:
        if not isinstance(raw, dict):
            continue
        requested = raw.get("requested_key")
        target = requested if requested is not None else raw.get("key")
        if not isinstance(target, str) or target not in wanted or raw.get("site") != site:
            continue
        try:
            read = ticketstore.canonicalize(raw)
        except TqError:
            put(target, (_UNCHECKED, None))
            continue
        moved = read.key != target
        put(target, (_TICKET, (raw, target if moved else None)))
    for entry in errors:
        if not isinstance(entry, dict):
            continue
        key, body = entry.get("key"), entry.get("error")
        if not isinstance(key, str) or key not in wanted or not isinstance(body, dict):
            continue
        code = body.get("code")
        put(key, (_GONE, None) if code == "not_found" else (_UNCHECKED, None))
    for key in conflicted:
        out[key] = (_UNCHECKED, None)
    return out


def reread(
    site: str,
    keys: Iterable[str],
    *,
    ticketctl: Ticketctl,
    now: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
    deadline_s: float = DEADLINE_S,
) -> DepartureResult:
    """``ticketctl get`` the ``keys`` of ``site`` in batches of 50 (no store access).

    Only ``tool_missing`` propagates (as ``TqError``); every other failure leaves the keys of its
    batch unchecked.
    """
    valid: list[str] = []
    bad = 0
    for key in dict.fromkeys(keys):
        try:
            valid.append(grammars.ticket_key(key, "a ticket key"))
        except TqError:
            bad += 1
    tickets: list[RereadTicket] = []
    gone: list[GoneKey] = []
    unchecked = bad
    calls = total = 0
    t0 = monotonic()
    stop = False
    for start in range(0, len(valid), BATCH_SIZE):
        asked = valid[start : start + BATCH_SIZE]
        remaining = deadline_s - (monotonic() - t0)
        if stop or remaining <= 0:
            unchecked += len(asked)
            continue
        read_at = now()
        try:
            res = gateway.ticketctl(
                ["--site", site, "get", *asked, f"--fields={GET_FIELDS}"],
                pass_env=ticketctl.pass_env,
                config=ticketctl.config,
                timeout=min(gateway.DEFAULT_TIMEOUT, remaining),
            )
        except TqError as exc:
            if exc.code == "tool_missing":
                raise
            unchecked += len(asked)
            continue
        calls += 1
        total += len(res.stdout.encode("utf-8", "replace")) + len(
            res.stderr.encode("utf-8", "replace")
        )
        if total > MAX_TOTAL_BYTES:
            stop = True
            unchecked += len(asked)
            continue
        outcomes = _batch_outcomes(site, asked, res)
        for key in asked:
            kind, payload = outcomes.get(key, (_UNCHECKED, None))
            if kind == _TICKET:
                raw, requested = payload
                tickets.append(RereadTicket(site, key, raw, read_at, requested))
            elif kind == _GONE:
                gone.append(GoneKey(site, key, read_at))
            else:
                unchecked += 1
    return DepartureResult(tuple(tickets), tuple(gone), unchecked, calls)


# --- the commit phase ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Applied:
    checked: int = 0
    unchecked: int = 0
    ended_claims: tuple[dict[str, Any], ...] = ()


def apply(tx: Tx, result: DepartureResult, *, hidden: HiddenRules) -> Applied:
    """Store the re-read results in the commit transaction (no ticketctl call, no member row).

    A key whose row is gone since the set was computed (a prune) counts as unchecked: the re-read
    never creates a ticket.
    """
    checked = 0
    unchecked = result.unchecked
    ended: list[dict[str, Any]] = []
    for item in sorted(result.tickets, key=lambda t: (t.site, t.key)):
        if model.load_ticket(tx.conn, item.site, item.key) is None:
            unchecked += 1
            continue
        res = ticketstore.write_ticket(
            tx, item.raw, read_at=item.read_at, hidden=hidden, board=None,
            requested_key=item.requested_key,
        )  # fmt: skip
        ended.extend(res.ended_claims)
        checked += 1
    for departed in sorted(result.gone, key=lambda g: (g.site, g.key)):
        if model.load_ticket(tx.conn, departed.site, departed.key) is None:
            unchecked += 1
            continue
        ticketstore.mark_gone(tx, departed.site, departed.key, read_at=departed.read_at)
        checked += 1
    return Applied(checked, unchecked, tuple(ended))


__all__ = [
    "BATCH_SIZE",
    "TOP_CANDIDATES",
    "Applied",
    "DepartureResult",
    "GoneKey",
    "RereadTicket",
    "apply",
    "reread",
    "reread_keys",
]
