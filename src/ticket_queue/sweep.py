"""The housekeeping sweep (issue #32; docs/interface.md, Store).

Every command that changes local state runs it first, in its own transaction (``manual._sweep``
and ``_sweep_first`` call ``run``; ``prune`` loops it). It does four things:

1. when the digest of the ``hidden.*`` lists changed: tombstones every stored row the lists hide
   and deletes the re-rank results that name them (``ticketstore.sweep_hidden``);
2. ends lapsed claims (``release`` record, reason ``lapsed``, ``post-release``);
3. drops pins that expired or whose ticket is ``done`` or ``gone`` (``pin_dropped``);
4. deletes skips past their ``until`` (no record).

Before all of that, a row of ``claims``, ``pins``, ``skips``, ``ticket_state`` or
``rerank_results`` whose site, key, board or hash is not UTF-8 is deleted by ``rowid``, silently
(``purge_damaged``, D-35).

A hidden ticket (``rules.is_hidden``: a tombstone, or a row the current config hides) is never
named or counted: its lapsed claim is ended and its expired pin dropped silently (no record, no
event, not in ``SweepResult``), and its pin is never dropped as done or gone (the store keeps no
state for a tombstone). A pin of a ticket in no pool (dormant) is not touched for that reason.

``--dry-run`` runs the same code inside a transaction the caller rolls back and writes no record.
Lapsed claims are bounded per call (``limit``); ``SweepResult.more`` says there may be more
(``limit`` claims were ended and the scan did not reach its end).
``spare`` names the one key ``release`` ends itself, so that it can report the claim's site.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from . import claims, logs, manual, model, ticketstore
from .cli import Context
from .hiddenrules import HiddenRules
from .refresh import delete_rerank_naming
from .rules import is_hidden, is_live
from .store import Tx

LIMIT = 500
_WELL_FORMED = "????-??-??T??:??:??Z"  # a GLOB: only readable ends are candidates


@dataclass
class SweepResult:
    """What a sweep did to visible tickets (a hidden ticket is in no count)."""

    claims_lapsed: int = 0
    more: bool = False


def dead_state(ticket: model.StoredTicket) -> str | None:
    """``gone`` or ``done`` for a stored (not hidden) ticket, else None."""
    if ticket.gone_at is not None:
        return "gone"
    status = ticket.fields.get("status")
    if isinstance(status, dict) and status.get("category") == "done":
        return "done"
    return None


def hidden_ident(conn: sqlite3.Connection, rules: HiddenRules, site: str, key: str) -> bool:
    """Whether ``(site, key)`` is hidden. A key with no row is hidden when its project is; a row
    that cannot be read, or whose site or key is not UTF-8, fails closed (hidden), so nothing about
    it is ever printed."""
    if model.is_undecodable(site, key):
        return True
    try:
        stored = model.load_ticket(conn, site, key)
    except ValueError:
        return True
    if stored is None:
        return rules.hides(key, ())
    return is_hidden(stored, rules)


def purge_damaged(conn: sqlite3.Connection) -> None:
    """Delete, silently and by ``rowid``, the claims, pins, skips, failure counters and re-rank
    results whose identifying text is damaged (D-35): they name nothing, and no query that binds
    the escaped text can find them, so a scan or a delete by name would never end."""
    for table, columns, delete in _IDENTS:
        conn.executemany(delete, [(r,) for r in model.damaged_rowids(conn, table, columns)])


_IDENTS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("claims", ("site", "key"), "DELETE FROM claims WHERE rowid = ?"),
    ("pins", ("site", "key"), "DELETE FROM pins WHERE rowid = ?"),
    ("skips", ("site", "key"), "DELETE FROM skips WHERE rowid = ?"),
    ("ticket_state", ("site", "key"), "DELETE FROM ticket_state WHERE rowid = ?"),
    ("rerank_results", ("board", "input_hash"), "DELETE FROM rerank_results WHERE rowid = ?"),
)


def run(
    tx: Tx, ctx: Context, now: datetime, *, limit: int = LIMIT, spare: str | None = None
) -> SweepResult:
    conn = tx.conn
    purge_damaged(conn)
    rules = manual._hidden(ctx)
    tombstoned = ticketstore.sweep_hidden(tx, rules)
    delete_rerank_naming(tx, {key for _site, key in tombstoned})
    result = SweepResult()
    _lapsed_claims(tx, ctx, rules, now, limit, result, spare)
    _pins(tx, ctx, rules, now)
    # by rowid, so no site or key text is decoded for the (many) skips that are still live
    for rowid, until in conn.execute('SELECT rowid, "until" FROM skips').fetchall():
        if not is_live(until, now):
            conn.execute("DELETE FROM skips WHERE rowid = ?", (rowid,))
    return result


def _spared(conn: sqlite3.Connection, spare: str | None) -> set[tuple[str, str]]:
    """The claims ``release KEY`` ends itself (so it can report the site): the key as typed and
    the keys it is an alias of."""
    if spare is None:
        return set()
    found = {("", spare)}
    rows = conn.execute("SELECT site, key FROM aliases WHERE alias_key = ?", (spare,))
    return found | {(r[0], r[1]) for r in rows}


def _lapsed_claims(
    tx: Tx,
    ctx: Context,
    rules: HiddenRules,
    now: datetime,
    limit: int,
    result: SweepResult,
    spare: str | None,
) -> None:
    conn = tx.conn
    spared = _spared(conn, spare)
    cutoff = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    after: tuple[str, str, str] = ("", "", "")
    ended = 0
    while True:
        # A keyset scan over the GLOB-matching rows, so an unreadable-but-matching value that
        # stays in the table is passed over and never hides a genuine lapsed claim behind it.
        rows = conn.execute(
            "SELECT expires_at, site, key FROM claims WHERE expires_at GLOB ? "
            "AND expires_at <= ? AND (expires_at, site, key) > (?, ?, ?) "
            "ORDER BY expires_at, site, key LIMIT ?",
            (_WELL_FORMED, cutoff, *after, limit),
        ).fetchall()
        for expires_at, site, key in rows:
            after = (expires_at, site, key)
            record = claims.get(conn, site, key)
            if record is None or record.live(now):
                continue
            if ("", key) in spared or (site, key) in spared:
                continue
            hidden = hidden_ident(conn, rules, site, key)
            if hidden or ctx.dry_run:
                conn.execute("DELETE FROM claims WHERE site = ? AND key = ?", (site, key))
            else:
                claims.end_lapsed(tx, ctx, record, claims.owner_board(conn, ctx, site, key))
            result.claims_lapsed += not hidden
            ended += 1
            if ended == limit:
                result.more = True  # a further page may remain
                return
        if len(rows) < limit:
            return


def _pin_reason(
    conn: sqlite3.Connection,
    rules: HiddenRules,
    now: datetime,
    site: str,
    key: str,
    expires: str | None,
) -> tuple[str | None, bool]:
    """``(reason, hidden)``: why the pin goes (expired, gone, done), None to keep it."""
    hidden = hidden_ident(conn, rules, site, key)
    if not is_live(expires, now):
        return "expired", hidden
    if hidden:
        return None, True  # a hidden ticket's state is not read: only its expiry ends the pin
    stored = model.load_ticket(conn, site, key)
    if stored is None:
        return "gone", False
    return dead_state(stored), False


def _pins(tx: Tx, ctx: Context, rules: HiddenRules, now: datetime) -> None:
    conn = tx.conn
    dropped: list[tuple[str, str, str, bool]] = []
    for site, key, _created, expires in manual._pins(conn):
        reason, hidden = _pin_reason(conn, rules, now, site, key, expires)
        if reason is not None:
            dropped.append((site, key, reason, hidden))
    for site, key, _reason, _hidden in dropped:
        conn.execute("DELETE FROM pins WHERE site = ? AND key = ?", (site, key))
    if dropped:
        manual._renumber(conn, [(s, k) for s, k, _, _ in manual._pins(conn)])
    if ctx.dry_run:
        return
    for site, key, reason, hidden in dropped:
        if hidden:  # the log never names a hidden ticket (#95)
            continue
        tx.append_log(
            logs.LogFile.from_config(ctx.cfg),
            {
                "event": "pin_dropped",
                "actor": claims.SYSTEM_ACTOR,
                "actor_source": "system",
                "decision_ids": [],
                "key": key,
                "site": site,
                "requested_keys": ticketstore.requested_keys(conn, site, key),
                "reason": reason,
            },
        )


def drop_pin(tx: Tx, ctx: Context, site: str, key: str, reason: str, *, silent: bool) -> None:
    """Delete one pin, renumber the list and (unless ``silent`` or a dry run) log ``reason``."""
    conn = tx.conn
    conn.execute("DELETE FROM pins WHERE site = ? AND key = ?", (site, key))
    manual._renumber(conn, [(s, k) for s, k, _, _ in manual._pins(conn)])
    if silent or ctx.dry_run:
        return
    tx.append_log(
        logs.LogFile.from_config(ctx.cfg),
        {
            "event": "pin_dropped",
            "actor": claims.SYSTEM_ACTOR,
            "actor_source": "system",
            "decision_ids": [],
            "key": key,
            "site": site,
            "requested_keys": ticketstore.requested_keys(conn, site, key),
            "reason": reason,
        },
    )
