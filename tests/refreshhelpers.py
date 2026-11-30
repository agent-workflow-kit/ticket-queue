"""Helpers for the ``refresh`` command tests (issue #21): configs, a movable clock, store peeks."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import cmd_refresh, statedir

from .cmdhelpers import run, write_config
from .fakes import FakeBins, ticket

T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)

CONFIG = """\
ticketctl:
  default_site: main
boards:
  main:
    source: {projects: [APP]}
    rules: {sprint: false}
  off:
    enabled: false
    source: {projects: [OFF]}
  second:
    source: {projects: [BCK]}
    rules: {sprint: false}
"""


class Clock:
    """``cmd_refresh``'s clock, movable by a test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: datetime = T0) -> None:
        self.at = start
        monkeypatch.setattr(cmd_refresh, "_now", lambda: self.at)

    def advance(self, **kw: float) -> None:
        self.at += timedelta(**kw)


def config(tmp_path: Path, text: str = CONFIG) -> Path:
    return write_config(tmp_path, text)


def seed_pool(fakebin: FakeBins, **over: Any) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-1"), ticket("APP-2"), ticket("BCK-1")],
        account={"account_id": "acct-me", "display_name": "Me"},
        **over,
    )


def refresh(
    capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str
) -> tuple[int, dict[str, Any], str]:
    """``refresh --json`` in this process: (exit code, parsed stdout or {}, stderr)."""
    code, out, err = run(capsys, cfg, "refresh", "--json", *argv)
    return code, (json.loads(out) if out.strip() else {}), err


def board(body: dict[str, Any], name: str) -> dict[str, Any]:
    return next(b for b in body["boards"] if b["board"] == name)


def state_db() -> Path:
    return statedir.state_directory() / "state.db"


def rows(sql: str, *args: Any) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(f"file:{state_db()}?mode=ro", uri=True)
    try:
        return [tuple(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def dump() -> list[str]:
    """Every table's rows, sorted: the logical content of the store."""
    conn = sqlite3.connect(f"file:{state_db()}?mode=ro", uri=True)
    try:
        return sorted(conn.iterdump())
    finally:
        conn.close()


def log_records() -> list[dict[str, Any]]:
    path = statedir.state_directory() / "log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]
