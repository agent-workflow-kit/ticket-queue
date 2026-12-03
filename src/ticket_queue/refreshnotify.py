"""When ``post-refresh`` fires, and writing its event (issue #30).

docs/interface.md, Hooks: ``post-refresh`` fires after a refresh in which a board's status or error
code changed (recovery included) or a claimed ticket's state changed (either direction), and at most
once per ``hooks.refresh_repeat`` while a board stays failed.

``snapshot`` reads the boards' stored status before the run; ``fires`` is the decision for one board
(shared by the event and by the ``--quiet`` rule, which prints a board failure only when it fires);
``notify`` runs in one write transaction after the boards committed: it decides, moves each claim's
``last_state`` forward, records ``last_notified_at`` of every board that fired and enqueues the one
event of the run (``boards[]`` lists the boards that fired, ``changed_claims[]`` the claims whose
state changed). Judgment calls: a board's first ever status ``ok`` fires nothing (there is no change
to report) while a first failure fires; a claim with no recorded ``last_state`` only records it;
hidden claims are neither reported nor tracked; the event is its own transaction after the boards'
commits (a crash between them loses the notice, never a state change).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import failures, grammars, outbox, readview, ticketout
from .config import Config
from .fetch import parse_ts
from .model import load_readable
from .rules import is_hidden
from .store import Store, format_ts

MAX_CHANGED_CLAIMS = 100
_STATUSES = frozenset({"ok", "refresh_failed", "truncated", "disabled", "excluded"})
_STATES = frozenset({"ok", "done", "gone", "reassigned", "moved"})


@dataclass(frozen=True)
class BoardState:
    status: str | None
    error_code: str | None
    lower_code: str | None
    last_notified_at: str | None


def _codes(error_json: Any) -> tuple[str | None, str | None]:
    if not isinstance(error_json, str):
        return None, None
    try:
        body = json.loads(error_json)
    except ValueError:
        return None, None
    if not isinstance(body, dict):
        return None, None
    code = body.get("code")
    details = body.get("details")
    lower = details.get("lower_error") if isinstance(details, dict) else None
    lower_code = lower.get("code") if isinstance(lower, dict) else None
    return (
        code if isinstance(code, str) and outbox._CODE.fullmatch(code) else None,
        lower_code if isinstance(lower_code, str) and outbox._CODE.fullmatch(lower_code) else None,
    )


def snapshot(conn: sqlite3.Connection, boards: Iterable[str]) -> dict[str, BoardState]:
    """The stored state of each board that has a row."""
    out: dict[str, BoardState] = {}
    for name in boards:
        row = conn.execute(
            "SELECT status, error_json, last_notified_at FROM boards WHERE name = ?", (name,)
        ).fetchone()
        if row is not None:
            code, lower = _codes(row[1])
            out[name] = BoardState(row[0], code, lower, row[2])
    return out


def fires(
    before: BoardState | None,
    status: str | None,
    error_code: str | None,
    last_notified_at: str | None,
    now: datetime,
    repeat: str,
) -> bool:
    """Whether the board's run fires ``post-refresh`` (a change, or the reminder)."""
    if status is None:
        return False
    if before is None or before.status is None:
        return failures.affects_exit(status)
    if status != before.status or error_code != before.error_code:
        return True
    if not failures.affects_exit(status):
        return False
    last = parse_ts(last_notified_at)
    return last is None or now - last >= grammars.parse_duration(repeat)


@dataclass
class Notice:
    boards: list[str] = field(default_factory=list)  # the boards that fired, in run order
    event_id: str | None = None
    changed_claims: int = 0


def _account(conn: sqlite3.Connection, site: str) -> str | None:
    row = conn.execute(
        "SELECT account_id FROM accounts WHERE site = ? ORDER BY fetched_at DESC LIMIT 1", (site,)
    ).fetchone()
    return None if row is None else str(row[0])


def _changed_claims(
    store_conn: sqlite3.Connection, cfg: Config, now: datetime
) -> tuple[list[tuple[str, str, str]], list[tuple[tuple[str, str, str], dict[str, Any]]]]:
    """The claims whose state moved: ``(silent, reportable)``.

    Both lists carry ``(site, key, new state)``; ``reportable`` also carries the payload entry.
    Nothing is written here: the caller advances ``last_state`` for the claims it reports (and
    for the silent ones, a first observation or an entry no payload can carry).
    """
    hidden = _hidden_rules(cfg)
    silent: list[tuple[str, str, str]] = []
    reportable: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    rows = store_conn.execute(
        "SELECT site, key, claimed_key, holder, labels_json, claimed_at, renewed_at, expires_at, "
        "ttl_s, last_state FROM claims ORDER BY site, key"
    ).fetchall()
    for site, key, claimed_key, holder, labels_json, c_at, r_at, e_at, ttl, last in rows:
        end = parse_ts(e_at)
        if end is None or end <= now:
            continue  # a lapsed claim's ticket is not news
        ticket = load_readable(store_conn, site, key)  # an unreadable row is not news (D-34)
        if ticket is None or is_hidden(ticket, hidden):
            continue
        try:
            labels = tuple(json.loads(labels_json))
        except ValueError:
            labels = ()
        claim = readview.ClaimRow(claimed_key, holder, labels, c_at, r_at, e_at, ttl)
        state = ticketout.claim_state(store_conn, ticket, claim, _account(store_conn, site))
        if state == last:
            continue
        ident = (site, key, state)
        safe_key = outbox._text(key, outbox._KEY)
        safe_site = outbox._text(site, outbox._SITE)
        if last not in _STATES or safe_key is None or safe_site is None:
            silent.append(ident)
            continue
        requested = [
            r[0]
            for r in store_conn.execute(
                "SELECT alias_key FROM aliases WHERE site = ? AND key = ?", (site, key)
            )
        ]
        reportable.append(
            (
                ident,
                {
                    "key": safe_key,
                    "site": safe_site,
                    "holder": outbox._text(holder, outbox._HOLDER),
                    "labels": outbox._safe_labels(labels),
                    "requested_keys": outbox._safe_keys(requested),
                    "ticket_state": state,
                    "previous_state": last,
                },
            )
        )
    return silent, reportable[:MAX_CHANGED_CLAIMS]


def _fit(board: str, entries: list[dict[str, Any]], claims: list[dict[str, Any]]) -> int:
    """How many of ``claims`` (a prefix) fit the payload cap together with ``entries``."""

    def fits(n: int) -> bool:
        extra = {"boards": entries, "changed_claims": claims[:n]}
        return outbox.board_payload_len("post-refresh", board, extra) <= outbox.MAX_PAYLOAD_BYTES

    low, high = 0, len(claims)
    while low < high:  # the size grows with n: the largest n that fits
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


def _hidden_rules(cfg: Config) -> Any:
    from .hiddenrules import HiddenRules

    return HiddenRules(projects=cfg.hidden.projects, labels=cfg.hidden.labels)


def notify(
    store: Store, cfg: Config, ran: list[str], before: dict[str, BoardState], now: datetime
) -> Notice:
    """Decide, record and enqueue (one write transaction). Call it for a real run only."""
    notice = Notice()
    with store.write() as tx:
        after = snapshot(tx.conn, ran)
        entries: list[dict[str, Any]] = []
        for name in ran:
            cur = after.get(name)
            if cur is None:
                continue
            if not fires(
                before.get(name), cur.status, cur.error_code, cur.last_notified_at, now,
                cfg.hooks.refresh_repeat,
            ):  # fmt: skip
                continue
            notice.boards.append(name)
            tx.conn.execute(
                "UPDATE boards SET last_notified_at = ? WHERE name = ?", (format_ts(now), name)
            )
            if cur.status not in _STATUSES or not outbox._BOARD.fullmatch(name):
                continue
            row = tx.conn.execute("SELECT status, retry_after FROM boards WHERE name = ?", (name,))
            stored = row.fetchone()
            hold = failures.retry_remaining({"status": stored[0], "retry_after": stored[1]}, now)
            prev = before.get(name)
            entries.append(
                {
                    "board": name,
                    "status": cur.status,
                    "previous_status": prev.status if prev and prev.status in _STATUSES else None,
                    "error_code": cur.error_code,
                    "lower_code": cur.lower_code,
                    "retry_after": hold,
                }
            )  # fmt: skip
        silent, reportable = _changed_claims(tx.conn, cfg, now)
        advance = list(silent)
        wanted = outbox.wanted(cfg.hooks, "post-refresh")
        first = entries[0]["board"] if entries else _first_board(ran, cfg)
        if not wanted or first is None:  # nobody can receive a report: every change is seen
            advance += [ident for ident, _ in reportable]
        else:
            claims = [entry for _, entry in reportable]
            fitting = _fit(first, entries, claims)
            advance += [ident for ident, _ in reportable[:fitting]]
            notice.changed_claims = fitting
            if entries or fitting:
                notice.event_id = outbox.new_event_id()
                try:
                    if not outbox.enqueue_board(
                        tx, cfg.hooks, "post-refresh", notice.event_id, board=first,
                        extra={"boards": entries, "changed_claims": claims[:fitting]},
                    ):  # fmt: skip
                        notice.event_id = None
                except ValueError:  # the boards committed: a notice that cannot be built is lost
                    notice.event_id = None
        for site, key, state in advance:
            tx.conn.execute(
                "UPDATE claims SET last_state = ? WHERE site = ? AND key = ?", (state, site, key)
            )
    return notice


def _first_board(ran: list[str], cfg: Config) -> str | None:
    for name in ran:
        if outbox._BOARD.fullmatch(name):
            return name
    return None
