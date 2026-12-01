"""Helpers for the ``prune`` and housekeeping-sweep tests (issue #32).

Rows are written straight into the test's ``state.db`` (the store of a test is the isolated default
state directory, see ``manualhelpers``), tickets through the single writer.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import statedir
from ticket_queue.store import format_ts

from .manualhelpers import CONFIG, config_file, dump, events, fails, log_records, ok, seed
from .readhelpers import add_claim, add_pin, add_skip, seed_ok, sql

DONE = {"name": "Done", "category": "done"}
TWO_DAYS = timedelta(days=2)


def stamp(**delta: float) -> str:
    """A time ``delta`` before now (a negative number is in the future), whole seconds."""
    return format_ts(datetime.now(UTC) - timedelta(**delta))


def age(key: str, days: float, *, site: str = "main") -> None:
    """Make the stored row last seen ``days`` ago."""
    at = stamp(days=days)
    sql(
        "UPDATE tickets SET last_seen = ?, read_at = ?, first_seen = ? WHERE site = ? AND key = ?",
        at,
        at,
        at,
        site,
        key,
    )


def make_done(key: str, days: float, *, site: str = "main") -> None:
    seed_ok(key, site=site, status=DONE)
    sql(
        "UPDATE tickets SET state_since = ? WHERE site = ? AND key = ?",
        stamp(days=days),
        site,
        key,
    )


def make_gone(key: str, days: float, *, site: str = "main") -> None:
    seed_ok(key, site=site)
    at = stamp(days=days)
    sql(
        "UPDATE tickets SET gone_at = ?, state_since = ? WHERE site = ? AND key = ?",
        at,
        at,
        site,
        key,
    )


def ticket_keys() -> list[str]:
    return [r[0] for r in sql("SELECT key FROM tickets ORDER BY site, key")]


def member_rows() -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in sql("SELECT key, board FROM board_members ORDER BY key, board")]


def alias_rows() -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in sql("SELECT alias_key, key FROM aliases ORDER BY alias_key")]


def claim_keys() -> list[str]:
    return [r[0] for r in sql("SELECT key FROM claims ORDER BY site, key")]


def pin_keys() -> list[tuple[str, int]]:
    return [(r[0], r[1]) for r in sql("SELECT key, pin_position FROM pins ORDER BY pin_position")]


def skip_keys() -> list[str]:
    return [r[0] for r in sql("SELECT key FROM skips ORDER BY site, key")]


def add_event(
    event_id: str,
    *,
    created_days: float,
    delivered_days: float | None = None,
    seq: int = 1,
    hook: str = "post-claim",
    entry: str = "0" * 64,
) -> None:
    sql(
        "INSERT INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, created_at, "
        "delivered_at) VALUES (?,?,?,?,?,?,?)",
        event_id,
        seq,
        hook,
        entry,
        "{}",
        stamp(days=created_days),
        None if delivered_days is None else stamp(days=delivered_days),
    )


def event_ids() -> list[str]:
    return [r[0] for r in sql("SELECT event_id FROM events ORDER BY seq, event_id")]


def add_rerank(
    board: str, input_hash: str, *, expires_days: float | None, keys: Sequence[str] = ()
) -> None:
    sql(
        "INSERT INTO rerank_results(board, input_hash, run_id, result_json, expires_at) "
        "VALUES (?,?,?,?,?)",
        board,
        input_hash,
        "a" * 32,
        json.dumps({"ranking": [{"key": k} for k in keys], "excluded": []}),
        None if expires_days is None else stamp(days=expires_days),
    )


def rerank_rows() -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in sql("SELECT board, input_hash FROM rerank_results ORDER BY 1, 2")]


def board_rows() -> list[str]:
    return [r[0] for r in sql("SELECT name FROM boards ORDER BY name")]


def add_board_row(name: str) -> None:
    sql("INSERT INTO boards(name, status) VALUES (?, 'ok')", name)


def add_member(key: str, board: str, *, site: str = "main") -> None:
    at = stamp(hours=1)
    sql(
        "INSERT INTO board_members(site, key, board, first_seen, last_seen) VALUES (?,?,?,?,?)",
        site,
        key,
        board,
        at,
        at,
    )


def add_alias(alias: str, key: str, *, site: str = "main") -> None:
    sql("INSERT INTO aliases(site, alias_key, key) VALUES (?,?,?)", site, alias, key)


def log_file_bytes() -> bytes:
    path: Path = statedir.state_directory() / "log.jsonl"
    return path.read_bytes() if path.exists() else b""


def prune(capsys: pytest.CaptureFixture[str], cfg: Path, *flags: str) -> dict[str, Any]:
    return ok(capsys, cfg, "prune", *flags, schema="prune")


def removed(body: dict[str, Any]) -> dict[str, int]:
    return {k: v for k, v in body["removed"].items() if v}


__all__ = [
    "CONFIG",
    "DONE",
    "TWO_DAYS",
    "add_alias",
    "add_board_row",
    "add_claim",
    "add_event",
    "add_member",
    "add_pin",
    "add_rerank",
    "add_skip",
    "age",
    "alias_rows",
    "board_rows",
    "claim_keys",
    "config_file",
    "dump",
    "event_ids",
    "events",
    "fails",
    "log_file_bytes",
    "log_records",
    "make_done",
    "make_gone",
    "member_rows",
    "ok",
    "pin_keys",
    "prune",
    "removed",
    "rerank_rows",
    "seed",
    "seed_ok",
    "skip_keys",
    "sql",
    "stamp",
    "ticket_keys",
]
