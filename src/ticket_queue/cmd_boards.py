"""``boards``: the configured boards in config order and their state (interface.md, Commands).

Registered in ``cli.HANDLERS`` by name (see ``cli._lazy``). Until the store exists (#11) the state
is what the config alone says: an enabled board has never been refreshed (``refreshed_at`` null,
so stale), a board with ``enabled: false`` is ``excluded`` and never stale. The members that need
the store (pool and claim counts, the last fetch, errors, retry time) are left out rather than
reported as zeros.

TODO(#11): read each board's stored state (status, refreshed_at, last_full_at, counts, error,
retry_after, warnings) and the undelivered outbox count.
TODO(#21): ``already_running`` and the refresh-written fields come with the refresh.
"""

from __future__ import annotations

from typing import Any

from . import render
from .cli import Context, Outcome
from .config import Config


def _state(cfg: Config, name: str) -> dict[str, Any]:
    board = cfg.boards[name]
    enabled = board.enabled
    return {
        "board": name,
        "site": board.site,
        "status": "ok" if enabled else "excluded",
        "refreshed_at": None,
        "stale": enabled,  # a board never refreshed is stale; an excluded board is never selected
        "source": board.source.model_dump(exclude_none=True),
        "rerank": "off" if not cfg.rerank_enabled(name) else "none",
        "warnings": [],
    }


def _text(boards: list[dict[str, Any]]) -> str:
    lines = []
    for b in boards:
        cells = [b["board"], b["site"] or "-", b["status"], b["refreshed_at"] or "-"]
        if b["stale"]:
            cells.append("stale")
        lines.append(render.sanitize_line(" ".join(cells)))
    return "".join(f"{line}\n" for line in lines)


def boards(ctx: Context) -> Outcome:
    cfg = ctx.cfg
    names = [n for n, b in cfg.boards.items() if ctx.site is None or b.site == ctx.site]
    states = [_state(cfg, n) for n in names]
    data: dict[str, Any] = {
        "count": len(states),
        "undelivered_events": 0,  # TODO(#11): the outbox
        "warnings": [],
        "refreshed_at": {s["board"]: s["refreshed_at"] for s in states},
        "stale": any(s["stale"] for s in states),
        "complete": True,
        "errors": [],
        "boards": states,
    }
    return Outcome(data=data, text=_text(states))
