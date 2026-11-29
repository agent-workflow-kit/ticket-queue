"""Helpers for the pin, unpin, move, skip and unskip tests (issue #28).

The store of a test is the isolated default state directory (the autouse fixture points
``XDG_STATE_HOME`` into the test's own temp directory), so the CLI under test and these helpers
open the same ``state.db``.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import logs, statedir, ticketstore
from ticket_queue.store import Store

from .cmdhelpers import run, run_json, write_config
from .fakes import ticket
from .helpers import validate_against

CONFIG = """\
ticketctl:
  default_site: main
boards:
  zeta:
    source: {query: mine}
  alpha:
    enabled: false
    site: other
    source: {projects: [ABC]}
  mid:
    source: {labels: [x]}
"""

LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def config_file(tmp_path: Path, text: str = CONFIG) -> Path:
    return write_config(tmp_path, text)


def seed(
    key: str,
    *,
    board: str | None = "zeta",
    site: str = "main",
    requested_key: str | None = None,
    **over: Any,
) -> None:
    """Store ``key`` through the single writer, a member of ``board`` (None: in no pool)."""
    raw = ticket(key, site=site, **over)
    if requested_key is not None:
        raw["requested_key"] = requested_key
    at = datetime.now(UTC) - timedelta(hours=1)
    with Store.open() as store, store.write() as tx:
        ticketstore.write_ticket(
            tx, raw, read_at=at, board=board, requested_key=requested_key
        )


def sql(statement: str, *args: Any) -> list[tuple[Any, ...]]:
    """One statement against the test's ``state.db`` (committed before it returns)."""
    path = statedir.state_directory() / "state.db"
    db = sqlite3.connect(path, isolation_level=None)
    try:
        return [tuple(r) for r in db.execute(statement, args)]
    finally:
        db.close()


def dump() -> list[str]:
    """Every table's rows, to assert that a command wrote nothing."""
    path = statedir.state_directory() / "state.db"
    db = sqlite3.connect(path, isolation_level=None)
    try:
        return list(db.iterdump())
    finally:
        db.close()


def pin_rows() -> list[tuple[str, str, int]]:
    return [
        (r[0], r[1], r[2])
        for r in sql("SELECT site, key, pin_position FROM pins ORDER BY pin_position")
    ]


def pin_keys() -> list[str]:
    return [k for _, k, _ in pin_rows()]


def log_records() -> list[dict[str, Any]]:
    """Every record of ``log.jsonl``, each checked against the log schema."""
    log = logs.LogFile(statedir.state_directory(), 1 << 20, 3)
    records = [dict(r) for r in log.records()]
    for rec in records:
        validate_against("log.json", rec)
    return records


def events(*names: str) -> list[dict[str, Any]]:
    return [r for r in log_records() if r["event"] in names]


def ok(
    capsys: pytest.CaptureFixture[str], config: Path, *argv: str, schema: str
) -> dict[str, Any]:
    """Run a command that must exit 0 and print an object of ``schema``."""
    code, body = run_json(capsys, config, *argv)
    assert code == 0, body
    validate_against(f"cli/{schema}.json", body)
    return body


def fails(
    capsys: pytest.CaptureFixture[str],
    config: Path,
    *argv: str,
    code: int,
    error: str,
    reason: str | None = None,
) -> dict[str, Any]:
    got, body = run_json(capsys, config, *argv)
    assert got == code, body
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == error
    assert body["error"]["reason"] == reason
    return body


__all__ = [
    "CONFIG",
    "LONG_AGO",
    "config_file",
    "dump",
    "events",
    "fails",
    "json",
    "log_records",
    "ok",
    "pin_keys",
    "pin_rows",
    "run",
    "seed",
    "sql",
]
