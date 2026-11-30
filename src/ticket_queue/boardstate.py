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

TODO(#23): ``eligible``, ``claimed``, ``pinned``, ``pinned_blocked`` and ``skipped`` need the
candidate evaluation of the read commands; they are left out rather than reported as zeros.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from . import grammars
from .config import Config
from .failures import retry_remaining
from .fetch import parse_ts
from .refresh import stored_state

ESTIMATE_KEY = "fields.estimate"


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


def estimate_ambiguous(conn: sqlite3.Connection, board: str) -> bool:
    """True when the board has live members and every one names ``estimate`` in ``incomplete``."""
    seen = 0
    for (raw,) in conn.execute(
        "SELECT t.ticket_json FROM board_members m JOIN tickets t "
        "ON t.site = m.site AND t.key = m.key WHERE m.board = ? AND t.hidden_at IS NULL",
        (board,),
    ):
        seen += 1
        try:
            incomplete = json.loads(raw).get("incomplete")
        except (ValueError, AttributeError):
            return False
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


def board_state(
    conn: sqlite3.Connection | None, cfg: Config, name: str, now: datetime
) -> dict[str, Any]:
    """The shared members of one configured board's entry (see the module docstring)."""
    board = cfg.boards[name]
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
        state["pool"] = conn.execute(
            "SELECT COUNT(*) FROM board_members WHERE board = ?", (name,)
        ).fetchone()[0]
        state["retry_after"] = retry_remaining(row, now) if enabled else None
        error = _error(row) if enabled else None
        if error is not None:
            state["error"] = error
            lower = (error.get("details") or {}).get("lower_error")
            if isinstance(lower, dict):
                state["lower_error"] = lower
    state["source"] = board.source.model_dump(exclude_none=True)
    state["rerank"] = "off" if not cfg.rerank_enabled(name) else "none"
    if enabled and conn is not None:
        if (
            board.site is not None
            and not conn.execute(
                "SELECT 1 FROM accounts WHERE site = ? LIMIT 1", (board.site,)
            ).fetchone()
        ):
            warnings.append(_warning("me_unknown", name))
        if estimate_ambiguous(conn, name):
            warnings.append(
                _warning(
                    "estimate_ambiguous",
                    name,
                    f"every ticket lacks a readable estimate; set ticketctl's {ESTIMATE_KEY}",
                )
            )
    state["warnings"] = warnings
    return state
