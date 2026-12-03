"""Helpers for the outbox tests (issue #30): configs with hooks, events, process checks."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from ticket_queue import outbox, statedir
from ticket_queue.config import Config, validate_config
from ticket_queue.store import Store

CLAIM_EXTRA = {
    "renewed": False,
    "claimed_at": "2026-12-01T09:00:00Z",
    "expires_at": "2026-12-04T09:00:00Z",
    "ttl_s": 259200,
}


def hooks_cfg(**hooks: list[dict[str, Any]]) -> Config:
    """A config whose hooks are ``{"post-claim": [{"cmd": ...}]}`` (names with ``_`` for ``-``)."""
    named = {name.replace("_", "-"): entries for name, entries in hooks.items()}
    return validate_config({"ticketctl": {"default_site": "main"}, "hooks": named})


def enqueue_claim(cfg: Config, *, key: str = "AB-1", n: int = 1) -> list[str]:
    """Write ``n`` post-claim events in their own transactions; their event ids."""
    ids = []
    for _ in range(n):
        event_id = outbox.new_event_id()
        with Store.open() as store, store.write() as tx:
            outbox.enqueue_ticket(
                tx, cfg.hooks, "post-claim", event_id, site="main", key=key, board="zeta",
                holder="h", labels=["run=7"], requested_keys=[], extra=CLAIM_EXTRA,
            )  # fmt: skip
        ids.append(event_id)
    return ids


def rows(where: str = "1=1") -> list[dict[str, Any]]:
    path = statedir.state_directory() / "state.db"
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute(f"SELECT * FROM events WHERE {where} ORDER BY seq")]
    finally:
        db.close()


def update(statement: str, *args: Any) -> None:
    path = statedir.state_directory() / "state.db"
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute(statement, args)
    finally:
        db.close()


def alive(pid: int) -> bool:
    """Whether ``pid`` is a running (not zombie) process."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return text.rsplit(")", 1)[1].split()[0] != "Z"


def dies(pid: int, seconds: float = 30.0) -> bool:
    """Whether ``pid`` exits (or is a zombie) within ``seconds``: a kill is asynchronous, so a check
    right after the call that sent it would race the process's death."""
    end = time.monotonic() + seconds
    while alive(pid):
        if time.monotonic() >= end:
            return False
        time.sleep(0.01)
    return True


def kill_recorded(path: Path) -> None:
    """Kill the one pid a hook recorded in ``path`` (it is a process the test caused)."""
    try:
        pid = int(path.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return
    if alive(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def payloads(directory: Path) -> list[dict[str, Any]]:
    out = [json.loads(p.read_text()) for p in sorted(directory.glob("*.json"))]
    return sorted(out, key=lambda p: p["seq"])
