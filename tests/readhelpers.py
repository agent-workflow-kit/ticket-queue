"""Helpers for the read-command tests (``list``, ``show``, the board counts; issue #23).

Rows are written straight into the test's ``state.db`` (the claim, pin and skip writers belong to
other issues), tickets through the single writer (``manualhelpers.seed``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from ticket_queue.store import Store

from .manualhelpers import seed
from .manualhelpers import sql as _sql

ACTIVE = {"id": 1, "name": "S1", "state": "active", "start": None, "end": None}
OLD = "2020-01-01T00:00:00Z"  # created long ago: the age signal is capped, scores never drift


def sql(statement: str, *args: Any) -> list[tuple[Any, ...]]:
    """``manualhelpers.sql``, creating the store first when the test has not yet."""
    Store.open().close()
    return _sql(statement, *args)


def stamp(delta: timedelta = timedelta(0)) -> str:
    return (datetime.now(UTC) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_ok(key: str, **over: Any) -> None:
    """A ticket that passes every default rule (an active sprint) and has a fixed, old age."""
    over.setdefault("sprints", [ACTIVE])
    over.setdefault("created", OLD)
    seed(key, **over)


def add_claim(
    key: str,
    *,
    site: str = "main",
    holder: str | None = "agent-1",
    labels: list[str] | None = None,
    ttl: timedelta = timedelta(hours=2),
    claimed_key: str | None = None,
) -> None:
    sql(
        "INSERT INTO claims(site, key, claimed_key, holder, labels_json, claimed_at, renewed_at, "
        "expires_at, ttl_s) VALUES (?,?,?,?,?,?,?,?,?)",
        site,
        key,
        claimed_key or key,
        holder,
        json.dumps(labels or []),
        stamp(timedelta(minutes=-5)),
        stamp(timedelta(minutes=-5)),
        stamp(ttl),
        int(ttl.total_seconds()),
    )


def add_pin(
    key: str, position: int, *, site: str = "main", expires: timedelta | None = None
) -> None:
    sql(
        "INSERT INTO pins(site, key, pin_position, created_at, expires_at) VALUES (?,?,?,?,?)",
        site,
        key,
        position,
        stamp(timedelta(minutes=-10)),
        None if expires is None else stamp(expires),
    )


def add_skip(
    key: str,
    *,
    site: str = "main",
    until: timedelta | None = None,
    reason: str | None = None,
    source: str = "human",
) -> None:
    sql(
        'INSERT INTO skips(site, key, source, reason, "until", created_at, actor) '
        "VALUES (?,?,?,?,?,?,?)",
        site,
        key,
        source,
        reason,
        None if until is None else stamp(until),
        stamp(timedelta(minutes=-10)),
        "human:t",
    )


def set_account(account_id: str, *, site: str = "main") -> None:
    sql(
        "INSERT INTO accounts(site, account_id, display_name, fetched_at) VALUES (?,?,?,?)",
        site,
        account_id,
        "Me",
        stamp(timedelta(hours=-1)),
    )


def mark_refreshed(board: str, *, ago: timedelta = timedelta(minutes=1)) -> str:
    at = stamp(-ago)
    sql(
        "INSERT INTO boards(name, last_refresh_at, last_full_at, status) VALUES (?,?,?,'ok')",
        board,
        at,
        at,
    )
    return at


def keys(body: dict[str, Any]) -> list[str]:
    return [t["key"] for t in body["tickets"]]
