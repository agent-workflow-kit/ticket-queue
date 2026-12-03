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
  per key the same way; a single-key batch's own exit 10 error envelope is that key's error; any
  other failure marks the whole batch unchecked. A list longer than the number of keys asked, a
  ``not_found`` at exit 0 with no ticket read, and a stub (a ticket ``get`` could not parse) are
  unchecked too. A failed re-read never fails the refresh.
* ``apply`` (the commit phase: store, no ticketctl) stores the results through the single writer.
  It never adds or removes a member row.

ticketctl's answer is untrusted: a key it names that was not asked for is ignored, nothing it
prints is echoed, and an answer with more entries than keys asked is not looked at.
The re-read phase has its own 600 s wall budget and 64 MiB output cap, separate from the fetch's.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import accounts, gateway, grammars, model, ticketstore
from .config_model import Board, Ticketctl
from .exitcodes import TqError
from .fetch import FIELDS, MAX_TOTAL_BYTES, FetchedTicket, FetchResult
from .hiddenrows import hidden_among
from .hiddenrules import HiddenRules
from .model import StoredTicket
from .ordering import Candidate, make_candidate, rank
from .query.sort import ident_key
from .rules import RuleInputs, StoreFacts, is_hidden, is_live
from .scoring import ScoreSettings
from .store import Tx, format_ts

BATCH_SIZE = 50
TOP_CANDIDATES = 100
GET_FIELDS = FIELDS + ",description"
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
    by_key = {t.key: t for t in fetched.tickets}
    chosen = {key for key in mine if key in claimed}
    for key in sorted(mine & pinned - claimed):
        try:
            old = model.load_ticket(conn, site, key)
        except model.UnreadableRow:
            continue  # hidden status unknown: fail closed, not re-read (D-34)
        row = _overlay(old, by_key[key]) if key in by_key else old
        if row is None or not is_hidden(row, hidden):  # a hidden pinned ticket is not re-read
            chosen.add(key)
    if unowned_claims:
        chosen |= {key for key in claimed if key not in owners}

    account_id = accounts.account_id(conn, site)
    inputs = RuleInputs.for_board(boards[board], hidden, account_id)
    settings = ScoreSettings.from_board(boards[board])
    candidates: list[Candidate] = []
    for key in sorted(mine):
        old = model.load_readable(conn, site, key)  # an unreadable row is no candidate (D-34)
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
    unchecked: int = 0  # every key that is not settled, ``unchecked_keys`` included
    calls: int = 0
    unchecked_keys: tuple[tuple[str, str], ...] = ()  # the ``(site, key)`` among them

    @property
    def checked(self) -> int:
        return len(self.tickets) + len(self.gone)


Outcome = tuple[str, Any]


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
        if not raw_tickets:  # exit 0 reads at least one ticket (a not_found-only answer is exit 10)
            return {}
        tickets, errors = raw_tickets, raw_errors
    elif res.returncode in _PER_KEY_EXITS and error is not None:
        details = error.get("details")
        listed = details.get("errors") if isinstance(details, dict) else None
        if isinstance(listed, list):
            errors = listed
        elif res.returncode == 10 and len(asked) == 1 and error.get("key") == asked[0]:
            errors = [{"key": asked[0], "error": error}]  # a single key's own envelope
        else:
            return {}
    else:
        return {}
    if len(tickets) > len(asked) or len(errors) > len(asked):
        return {}  # a window over a longer list could hide an entry that conflicts

    wanted = set(asked)
    out: dict[str, Outcome] = {}
    conflicted: set[str] = set()
    landed: set[str] = set()  # canonical keys of the tickets returned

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
        if "ticket" in read.incomplete:  # a stub verified nothing
            put(target, (_UNCHECKED, None))
            continue
        moved = read.key != target
        landed.add(read.key)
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
    for key, (kind, _payload) in list(out.items()):
        if kind == _GONE and key in landed:  # a moved ticket now lives under this key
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
    seen: set[str] = set()
    bad = 0
    for key in keys:
        try:
            norm = grammars.ticket_key(key, "a ticket key")
        except TqError:
            bad += 1
            continue
        if norm not in seen:  # de-duplicate after upper-casing
            seen.add(norm)
            valid.append(norm)
    tickets: list[RereadTicket] = []
    gone: list[GoneKey] = []
    unchecked = bad
    unsettled: list[tuple[str, str]] = []
    calls = total = 0
    t0 = monotonic()
    stop = False
    for start in range(0, len(valid), BATCH_SIZE):
        asked = valid[start : start + BATCH_SIZE]
        remaining = deadline_s - (monotonic() - t0)
        if stop or remaining <= 0:
            unchecked += len(asked)
            unsettled.extend((site, k) for k in asked)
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
            if exc.reason == "output_too_large":  # the flood counts as the whole cap
                total += MAX_TOTAL_BYTES
                stop = True
            unchecked += len(asked)
            unsettled.extend((site, k) for k in asked)
            continue
        calls += 1
        total += len(res.stdout.encode("utf-8", "replace")) + len(
            res.stderr.encode("utf-8", "replace")
        )
        if total > MAX_TOTAL_BYTES:
            stop = True
            unchecked += len(asked)
            unsettled.extend((site, k) for k in asked)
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
                unsettled.append((site, key))
    return DepartureResult(tuple(tickets), tuple(gone), unchecked, calls, tuple(unsettled))


# --- the commit phase ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Applied:
    checked: int = 0
    unchecked: int = 0
    ended_claims: tuple[dict[str, Any], ...] = ()


def apply(tx: Tx, result: DepartureResult, *, hidden: HiddenRules) -> Applied:
    """Store the re-read results in the commit transaction (no ticketctl call, no member row).

    A key whose row is gone since the set was computed (a prune), a write the newer-read-wins rule
    refused, and a gone key a re-read ticket of this result landed on count as unchecked: the
    re-read never creates a ticket.
    """
    checked = 0
    # a hidden ticket is re-read (a claim ending on it needs that) but is in no count (#95)
    unchecked = result.unchecked - len(hidden_among(tx.conn, hidden, result.unchecked_keys))
    ended: list[dict[str, Any]] = []
    written: set[tuple[str, str]] = set()  # canonical keys the re-read tickets landed on
    for item in sorted(result.tickets, key=lambda t: (t.site, t.key)):
        if not model.has_row(tx.conn, item.site, item.key):
            unchecked += 1
            continue
        was_hidden = bool(hidden_among(tx.conn, hidden, [(item.site, item.key)]))
        res = ticketstore.write_ticket(
            tx, item.raw, read_at=item.read_at, hidden=hidden, board=None,
            requested_key=item.requested_key,
        )  # fmt: skip
        written.add((res.site, res.key))
        ended.extend(res.ended_claims)
        if was_hidden or hidden_among(tx.conn, hidden, [(res.site, res.key)]):
            continue
        if res.applied:
            checked += 1
        else:  # a newer read won: this one verified nothing
            unchecked += 1
    for departed in sorted(result.gone, key=lambda g: (g.site, g.key)):
        ident = (departed.site, departed.key)
        is_hidden = bool(hidden_among(tx.conn, hidden, [ident]))
        if ident in written:  # a moved ticket now lives there
            if not is_hidden:
                unchecked += 1
            continue
        if is_hidden:
            ticketstore.mark_gone(tx, *ident, read_at=departed.read_at)
            continue
        if not model.has_row(tx.conn, departed.site, departed.key):
            unchecked += 1
            continue
        if ticketstore.mark_gone(tx, departed.site, departed.key, read_at=departed.read_at).applied:
            checked += 1
        else:
            unchecked += 1
    return Applied(checked, unchecked, tuple(ended))


# the classification of one ``get`` answer, shared with ``liveread.get_batch`` (``next --claim``)
batch_outcomes = _batch_outcomes
TICKET, GONE, UNCHECKED = _TICKET, _GONE, _UNCHECKED

__all__ = [
    "BATCH_SIZE",
    "GONE",
    "TICKET",
    "UNCHECKED",
    "batch_outcomes",
    "TOP_CANDIDATES",
    "Applied",
    "DepartureResult",
    "GoneKey",
    "RereadTicket",
    "apply",
    "reread",
    "reread_keys",
]
