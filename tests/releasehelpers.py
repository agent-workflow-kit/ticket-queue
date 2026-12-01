"""Helpers for the ``release`` tests (issue #26): claim rows and failure counters."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from ticket_queue.store import format_ts

from .manualhelpers import CONFIG, config_file, dump, events, fails, log_records, ok, seed, sql

LOW_MAX = CONFIG + "claim:\n  max_failures: 1\n"
FIVE_MAX = CONFIG + "claim:\n  max_failures: 5\n"
FROZEN = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)


def hold(
    key: str,
    holder: str | None = "h",
    *,
    site: str = "main",
    lapsed: bool = False,
    labels: Sequence[str] = (),
    now: datetime | None = None,
    ttl_s: int = 3600,
) -> None:
    """A claim row on ``key`` (live for an hour, or ended an hour ago)."""
    base = now or datetime.now(UTC)
    claimed = base - timedelta(hours=2)
    expires = base - timedelta(hours=1) if lapsed else base + timedelta(hours=1)
    sql(
        "INSERT INTO claims(site, key, claimed_key, holder, labels_json, claimed_at, renewed_at, "
        "expires_at, ttl_s) VALUES (?,?,?,?,?,?,?,?,?)",
        site,
        key,
        key,
        holder,
        json.dumps(list(labels)),
        format_ts(claimed),
        format_ts(claimed),
        format_ts(expires),
        ttl_s,
    )


def failures(site: str = "main", key: str = "AB-1") -> int:
    rows = sql(
        "SELECT consecutive_failures FROM ticket_state WHERE site = ? AND key = ?", site, key
    )
    return int(rows[0][0]) if rows else 0


def set_failures(count: int, *, site: str = "main", key: str = "AB-1") -> None:
    sql(
        "INSERT INTO ticket_state(site, key, consecutive_failures) VALUES (?,?,?) "
        "ON CONFLICT(site, key) DO UPDATE SET consecutive_failures = excluded.consecutive_failures",
        site,
        key,
        count,
    )


def claim_keys() -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in sql("SELECT site, key FROM claims ORDER BY site, key")]


def skip_rows() -> list[tuple[Any, ...]]:
    return sql('SELECT site, key, source, reason, "until", created_at, actor FROM skips')


__all__ = [
    "FIVE_MAX",
    "FROZEN",
    "LOW_MAX",
    "claim_keys",
    "config_file",
    "dump",
    "events",
    "fails",
    "failures",
    "hold",
    "log_records",
    "ok",
    "seed",
    "set_failures",
    "skip_rows",
    "sql",
]
