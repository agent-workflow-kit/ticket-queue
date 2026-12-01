"""A board's state as the ``boards`` and ``refresh`` outputs show it (``board_state`` in defs.json).

``board_state`` reads the stored ``boards`` row, the member rows and the accounts table in the
caller's read transaction and returns the members both commands share; ``refresh`` adds the
members of its own run (``already_running``, ``mode``, ``fetch``, ``counts``, ...) on top.

A board with no stored row (never refreshed) keeps the short shape: ``status`` ok, ``refreshed_at``
null, ``stale`` true, and (in an existing store) the ``me_unknown`` warning while its site has no
stored account. With no store at all (``conn`` is None: the state database does not exist yet) every
board has the short shape and no warning, because nothing was ever stored to warn about.
Only text this tool wrote reaches the output: the stored ``error_json`` is the
fixed-message body of ``failures.Failure.error_body``.

``eligible``, ``claimed``, ``pinned``, ``pinned_blocked`` and ``skipped`` are the counts of the
read commands' evaluation (``readview.View.counts``), passed in by the caller so that ``boards``,
``refresh`` and ``list`` agree; with no store, or for an excluded board, they are left out rather
than reported as zeros.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from . import grammars, model
from .config import Config
from .failures import retry_remaining
from .fetch import parse_ts
from .hiddenrules import NO_HIDDEN, HiddenRules
from .model import StoredTicket
from .refresh import stored_state
from .rerank import results as rerank_results
from .rules import is_hidden

ESTIMATE_KEY = "fields.estimate"
ZERO: dict[str, int] = {
    "eligible": 0,
    "claimed": 0,
    "pinned": 0,
    "pinned_blocked": 0,
    "skipped": 0,
}


def _warning(code: str, board: str, message: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code}
    if message is not None:
        out["message"] = message
    out["board"] = board
    return out


def _stale(refreshed_at: str | None, stale_after: str, now: datetime) -> bool:
    moment = parse_ts(refreshed_at)
    if moment is None:
        return True
    return now - moment > grammars.parse_duration(stale_after)


class Unreadable:
    """A member whose stored row cannot be read (a corrupt ``ticket_json``): never hidden."""


UNREADABLE = Unreadable()


def visible_members(
    conn: sqlite3.Connection, board: str, hidden: HiddenRules
) -> Iterator[StoredTicket | Unreadable | None]:
    """The board's member rows that are not hidden (None: a member with no ticket row).

    The same predicate as the read commands' (``rules.is_hidden``: a tombstone, or a stored row
    the current ``hidden.*`` lists hide), so a hidden ticket is in no count or warning (#95).
    """
    for site, key in conn.execute(
        "SELECT site, key FROM board_members WHERE board = ? ORDER BY site, key", (board,)
    ).fetchall():
        try:
            ticket = model.load_ticket(conn, site, key)
        except ValueError:
            yield UNREADABLE
            continue
        if ticket is None or not is_hidden(ticket, hidden):
            yield ticket


def estimate_ambiguous(
    conn: sqlite3.Connection, board: str, hidden: HiddenRules = NO_HIDDEN
) -> bool:
    """True when the board has live members and every one names ``estimate`` in ``incomplete``."""
    seen = 0
    for ticket in visible_members(conn, board, hidden):
        if ticket is None:
            continue
        seen += 1
        if isinstance(ticket, Unreadable):
            return False
        incomplete = ticket.fields.get("incomplete") if isinstance(ticket.fields, dict) else None
        if not isinstance(incomplete, list) or "estimate" not in incomplete:
            return False
    return seen > 0


def _error(row: dict[str, Any]) -> dict[str, Any] | None:
    raw = row.get("error_json")
    if not isinstance(raw, str):
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _rerank_status(conn: sqlite3.Connection | None, cfg: Config, name: str, now: datetime) -> str:
    """off, none, ok (a valid result applies), expired, or failed (the last run failed)."""
    if not cfg.rerank_enabled(name):
        return "off"
    if conn is None:
        return "none"
    stored = rerank_results.latest(conn, name)
    if stored is not None:
        return "expired" if stored.expired(now) else "ok"
    return "failed" if rerank_results.get_state(conn, name).last_outcome == "failed" else "none"


def board_state(
    conn: sqlite3.Connection | None,
    cfg: Config,
    name: str,
    now: datetime,
    *,
    counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """The shared members of one configured board's entry (see the module docstring).

    ``counts`` (``ZERO``'s keys) is added for an enabled board when given.
    """
    board = cfg.boards[name]
    hidden = HiddenRules(projects=cfg.hidden.projects, labels=cfg.hidden.labels)
    enabled = board.enabled
    row = stored_state(conn, name) if conn is not None else None
    refreshed = row.get("last_refresh_at") if row else None
    status = "excluded" if not enabled else (row.get("status") if row else None) or "ok"
    state: dict[str, Any] = {
        "board": name,
        "site": board.site,
        "status": status,
        "refreshed_at": refreshed,
        "stale": enabled and _stale(refreshed, cfg.refresh.stale_after, now),
    }
    warnings: list[dict[str, Any]] = []
    if row is not None:
        assert conn is not None
        state["last_full_at"] = row.get("last_full_at")
        state["pool"] = sum(1 for _ in visible_members(conn, name, hidden))
        state["retry_after"] = retry_remaining(row, now) if enabled else None
        error = _error(row) if enabled else None
        if error is not None:
            state["error"] = error
            lower = (error.get("details") or {}).get("lower_error")
            if isinstance(lower, dict):
                state["lower_error"] = lower
    if enabled and conn is not None and counts is not None:
        state.update(counts)
    state["source"] = board.source.model_dump(exclude_none=True)
    state["rerank"] = _rerank_status(conn, cfg, name, now)
    if enabled and conn is not None:
        if (
            board.site is not None
            and not conn.execute(
                "SELECT 1 FROM accounts WHERE site = ? LIMIT 1", (board.site,)
            ).fetchone()
        ):
            warnings.append(_warning("me_unknown", name))
        if estimate_ambiguous(conn, name, hidden):
            warnings.append(
                _warning(
                    "estimate_ambiguous",
                    name,
                    f"every ticket lacks a readable estimate; set ticketctl's {ESTIMATE_KEY}",
                )
            )
    state["warnings"] = warnings
    return state
