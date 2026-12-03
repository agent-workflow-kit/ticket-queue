"""The retention phases of ``prune`` (issue #32; docs/interface.md, Store and Claims).

Each phase runs inside one write transaction the caller opens, deletes at most ``limit`` rows of
its kind and returns True when another call may find more. A real run calls a phase in a loop (one
transaction per call, so every transaction is bounded and an interrupt rolls back at most one
batch); a dry run calls each phase once with a huge limit inside a transaction it rolls back, so
the report is exactly what a run does. Every condition is re-checked inside the transaction that
acts on it (the write lock is held from the first read), so a claim renewed, released or created
meanwhile is never deleted from under its holder and no row is counted twice.

A hidden ticket (``sweep.hidden_ident``) is in no count and in no record. A row that cannot be
read (damaged JSON) fails closed: it is treated as hidden, and one such row never aborts a phase.

``ticket_state`` is not in the spec's list of what keeps a ticket, but
``ticketstore.delete_tickets`` says to check it: a ticket whose failure count is above zero is
kept (the count survives claims); a zero count goes with its ticket.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from . import claims, grammars, manual, model, outbox, sweep, ticketstore
from .cli import Context
from .hiddenrules import HiddenRules
from .rerank.results import STATE_PREFIX
from .store import Tx, format_ts

BATCH = 500
UNBOUNDED = 1 << 40
_WELL_FORMED = "????-??-??T??:??:??Z"


@dataclass
class Counts:
    """The ``removed`` object of the ``prune`` output."""

    tickets: int = 0
    member_rows: int = 0
    rerank_results: int = 0
    events: int = 0
    events_expired: int = 0
    claims_lapsed: int = 0
    claims_released: int = 0
    tmp_dirs: int = 0
    sessions: int = 0

    def as_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass
class Cursor:
    """Where a keyset scan stopped, so a row a phase keeps is not looked at again."""

    after: tuple[str, str] = ("", "")
    raw_after: tuple[bytes, bytes] = (b"", b"")  # the ticket scan's position, as stored bytes


@dataclass
class State:
    ctx: Context
    counts: Counts = field(default_factory=Counts)
    cursors: dict[str, Cursor] = field(default_factory=dict)

    def cursor(self, name: str) -> Cursor:
        return self.cursors.setdefault(name, Cursor())

    def rules(self) -> HiddenRules:
        return manual._hidden(self.ctx)

    def enabled(self) -> set[str]:
        return manual._enabled_boards(self.ctx)


def _cutoff(now: datetime, duration: str, what: str) -> str:
    return format_ts(now - grammars.parse_duration(duration, what))


def sweep_phase(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    result = sweep.run(tx, st.ctx, now, limit=limit)
    st.counts.claims_lapsed += result.claims_lapsed
    return result.more


def events(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    """Undelivered events past ``retention.events`` (``outbox.expire``) and old delivered ones."""
    cfg = st.ctx.cfg
    expired = outbox.expire(tx, cfg, limit=limit, dry_run=st.ctx.dry_run)
    st.counts.events_expired += expired
    cutoff = _cutoff(now, cfg.retention.events, "retention.events")
    rows = tx.conn.execute(
        "SELECT event_id, entry_cmd_sha256 FROM events WHERE delivered_at IS NOT NULL "
        "AND delivered_at <= ? ORDER BY delivered_at, event_id, entry_cmd_sha256 LIMIT ?",
        (cutoff, limit),
    ).fetchall()
    for event_id, sha in rows:
        st.counts.events += tx.conn.execute(
            "DELETE FROM events WHERE event_id = ? AND entry_cmd_sha256 = ? "
            "AND delivered_at IS NOT NULL",
            (event_id, sha),
        ).rowcount
    return (expired == limit and not st.ctx.dry_run) or len(rows) == limit


def claims_released(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    """Claims on a ticket that has been done or gone for more than ``claim.dead_grace``."""
    ctx, conn, cur = st.ctx, tx.conn, st.cursor("claims")
    cutoff = _cutoff(now, ctx.cfg.claim.dead_grace, "claim.dead_grace")
    rows = conn.execute(
        "SELECT c.site, c.key FROM claims c JOIN tickets t ON t.site = c.site AND t.key = c.key "
        "WHERE t.hidden_at IS NULL AND t.state_since GLOB ? AND t.state_since <= ? "
        "AND (c.site, c.key) > (?, ?) ORDER BY c.site, c.key LIMIT ?",
        (_WELL_FORMED, cutoff, *cur.after, limit),
    ).fetchall()
    rules = st.rules()
    for site, key in rows:
        cur.after = (site, key)
        try:
            stored = model.load_ticket(conn, site, key)
        except ValueError:
            continue  # a damaged row: the claim stays (it lapses by its TTL)
        record = claims.get(conn, site, key)
        if stored is None or record is None or sweep.dead_state(stored) is None:
            continue
        if sweep.hidden_ident(conn, rules, site, key):
            continue
        conn.execute("DELETE FROM claims WHERE site = ? AND key = ?", (site, key))
        if not ctx.dry_run:
            claims.log_release(
                tx,
                ctx,
                {
                    "site": site,
                    "key": key,
                    "holder": record.holder,
                    "labels": list(record.labels),
                    "claimed_at": record.claimed_at,
                    "reason": "pruned",
                },
                claims.owner_board(conn, ctx, site, key),
            )
        st.counts.claims_released += 1
    return len(rows) == limit


def _in_pool(conn: sqlite3.Connection, enabled: set[str], site: str, key: str) -> bool:
    members = conn.execute(
        "SELECT board FROM board_members WHERE site = ? AND key = ?", (site, key)
    )
    return any(r[0] in enabled for r in members)


def pins(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    """Pins of a ticket in no pool since ``retention.tickets`` from its ``last_seen``."""
    ctx, conn, cur = st.ctx, tx.conn, st.cursor("pins")
    cutoff = _cutoff(now, ctx.cfg.retention.tickets, "retention.tickets")
    rows = conn.execute(
        "SELECT p.site, p.key FROM pins p JOIN tickets t ON t.site = p.site AND t.key = p.key "
        "WHERE t.last_seen <= ? AND (p.site, p.key) > (?, ?) ORDER BY p.site, p.key LIMIT ?",
        (cutoff, *cur.after, limit),
    ).fetchall()
    rules, enabled = st.rules(), st.enabled()
    for site, key in rows:
        cur.after = (site, key)
        if _in_pool(conn, enabled, site, key):
            continue
        hidden = sweep.hidden_ident(conn, rules, site, key)
        sweep.drop_pin(tx, ctx, site, key, "retention", silent=hidden)
    return len(rows) == limit


def boards(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    """Member and board rows of removed, renamed or excluded boards; expired re-rank results."""
    conn, enabled, rules = tx.conn, st.enabled(), st.rules()
    foreign = ticketstore.foreign_members(conn, enabled, limit)
    ticketstore.delete_member_rows(tx, foreign)
    st.counts.member_rows += sum(
        not sweep.hidden_ident(conn, rules, site, key) for site, key, _board in foreign
    )
    marks = ",".join("?" * len(enabled))
    conn.execute(f"DELETE FROM boards WHERE name NOT IN ({marks})", sorted(enabled))  # noqa: S608
    doomed = conn.execute(
        "SELECT board, input_hash FROM rerank_results "
        f"WHERE board NOT IN ({marks}) OR (expires_at GLOB ? AND expires_at <= ?) "  # noqa: S608
        "ORDER BY board, input_hash LIMIT ?",
        [*sorted(enabled), _WELL_FORMED, format_ts(now), limit],
    ).fetchall()
    for board, input_hash in doomed:
        st.counts.rerank_results += conn.execute(
            "DELETE FROM rerank_results WHERE board = ? AND input_hash = ?", (board, input_hash)
        ).rowcount
    conn.execute(  # the run state of a removed or excluded board (``rerank.results.State``)
        "DELETE FROM meta WHERE key GLOB ? AND substr(key, ?) NOT IN (" + marks + ")",  # noqa: S608
        [f"{STATE_PREFIX}*", len(STATE_PREFIX) + 1, *sorted(enabled)],
    )
    return len(foreign) == limit or len(doomed) == limit


def orphans(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    """Member rows with no ticket row, failure counters of nothing, aliases to no ticket."""
    conn, rules = tx.conn, st.rules()
    rows = ticketstore.orphan_members(conn, limit)
    ticketstore.delete_member_rows(tx, rows)
    st.counts.member_rows += sum(not rules.hides(key, ()) for _site, key, _board in rows)
    counters = conn.execute(
        "DELETE FROM ticket_state WHERE rowid IN (SELECT s.rowid FROM ticket_state s WHERE "
        "NOT EXISTS (SELECT 1 FROM tickets t WHERE t.site = s.site AND t.key = s.key) "
        "AND NOT EXISTS (SELECT 1 FROM claims c WHERE c.site = s.site AND c.key = s.key) "
        "LIMIT ?)",
        (limit,),
    ).rowcount
    ticketstore.prune_aliases(tx)
    return len(rows) == limit or counters == limit


def _delete_unnamable(conn: sqlite3.Connection, raw_site: bytes, raw_key: bytes) -> None:
    """Delete a ticket row whose ``site`` or ``key`` is not UTF-8, and what hangs on it."""
    for table in ("board_members", "tickets", "ticket_state"):
        conn.execute(
            f"DELETE FROM {table} WHERE CAST(site AS BLOB) = ? AND CAST(key AS BLOB) = ?",  # noqa: S608
            (raw_site, raw_key),
        )


def tickets(tx: Tx, st: State, now: datetime, limit: int) -> bool:
    """Tombstones nothing keeps, and tickets in no pool since ``retention.tickets``.

    Kept by: a member row, a claim, a pin, a live skip or a failure count above zero on a visible
    ticket (a tombstone needs no age and no member row, and its counter goes with it).
    """
    ctx, conn, cur = st.ctx, tx.conn, st.cursor("tickets")
    cutoff = _cutoff(now, ctx.cfg.retention.tickets, "retention.tickets")
    rows = conn.execute(
        "SELECT CAST(t.site AS BLOB), CAST(t.key AS BLOB) FROM tickets t "
        "WHERE (CAST(t.site AS BLOB), CAST(t.key AS BLOB)) > (?, ?) "
        "AND (t.hidden_at IS NOT NULL OR (t.last_seen <= ? AND NOT EXISTS "
        "(SELECT 1 FROM board_members m WHERE m.site = t.site AND m.key = t.key))) "
        "AND NOT EXISTS (SELECT 1 FROM claims c WHERE c.site = t.site AND c.key = t.key) "
        "AND NOT EXISTS (SELECT 1 FROM pins p WHERE p.site = t.site AND p.key = t.key) "
        "AND NOT EXISTS (SELECT 1 FROM skips s WHERE s.site = t.site AND s.key = t.key AND "
        '(s."until" IS NULL OR s."until" NOT GLOB ? OR s."until" > ?)) '
        "AND NOT EXISTS (SELECT 1 FROM ticket_state z WHERE z.site = t.site AND z.key = t.key "
        "AND z.consecutive_failures > 0 AND t.hidden_at IS NULL) ORDER BY t.site, t.key LIMIT ?",
        (*cur.raw_after, cutoff, _WELL_FORMED, format_ts(now), limit),
    ).fetchall()
    rules = st.rules()
    by_site: dict[str, list[str]] = {}
    for raw_site, raw_key in rows:
        raw_site, raw_key = bytes(raw_site), bytes(raw_key)
        cur.raw_after = (raw_site, raw_key)
        try:
            site, key = raw_site.decode("utf-8"), raw_key.decode("utf-8")
        except UnicodeDecodeError:
            # No key names this row (D-34): nothing can pin or claim it by name, and nothing can
            # show it, so it goes by its stored bytes once it is old enough, like any other.
            _delete_unnamable(conn, raw_site, raw_key)
            continue
        by_site.setdefault(site, []).append(key)
        members = conn.execute(
            "SELECT count(*) FROM board_members WHERE site = ? AND key = ?", (site, key)
        ).fetchone()[0]
        if not sweep.hidden_ident(conn, rules, site, key):
            st.counts.tickets += 1
            st.counts.member_rows += members
    for site, keys in by_site.items():
        ticketstore.delete_tickets(tx, site, keys)
        for key in keys:
            # The state row holds a zero count, or belongs to a hidden ticket (the query above
            # keeps only visible tickets whose failure count is above zero).
            conn.execute("DELETE FROM ticket_state WHERE site = ? AND key = ?", (site, key))
    if rows:
        ticketstore.prune_aliases(tx)
    return len(rows) == limit


# The order of a run: what ends claims and pins first, so the tickets they kept can go last.
PHASES = (events, claims_released, pins, boards, orphans, tickets)
