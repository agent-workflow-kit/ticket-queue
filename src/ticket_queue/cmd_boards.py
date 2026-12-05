"""``boards``: the configured boards in config order and their state (interface.md, Commands).

Registered in ``cli.HANDLERS`` by name (see ``cli._lazy``). Each board's entry is read from the
store in one read transaction (``boardstate``): status, ``refreshed_at``, ``stale``,
``last_full_at``, pool size, the stored error with the seconds left before a rate-limited board is
called again, and the board warnings. A board never refreshed keeps the short shape (``ok``,
``refreshed_at`` null, stale); a missing store is not created (every board has the short shape);
a board with ``enabled: false`` is ``excluded`` and never stale.

``undelivered_events`` is the outbox count (rows not yet delivered, one per hook entry).
``eligible``, ``claimed``, ``pinned``, ``pinned_blocked`` and ``skipped`` are counted from the
same evaluation as ``list`` (``readview``), so the two agree.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import boardstate, failures, outbox, readview, render, ticketout
from .cli import Context, Outcome
from .store import Store
from .store import exists as store_exists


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
    now = datetime.now(UTC)
    undelivered = 0
    notes: list[str] = []
    warnings: list[dict[str, Any]] = []
    if store_exists():  # a missing store is not created by a read
        with Store.open(now=now) as store, store.read() as conn:
            enabled = [n for n, b in cfg.boards.items() if b.enabled]
            view = readview.load(conn, ctx, now, enabled)
            states = ticketout.board_states(conn, ctx, view, names)
            notes = readview.unreadable_note(view)
            warnings = readview.unreadable_warnings(view)
            undelivered = outbox.undelivered_count(conn)
    else:
        states = [boardstate.board_state(None, cfg, n, now) for n in names]
    data: dict[str, Any] = {
        "count": len(states),
        "undelivered_events": undelivered,
        "warnings": warnings,
        "refreshed_at": {s["board"]: s["refreshed_at"] for s in states},
        "stale": any(s["stale"] for s in states),
        "complete": not any(failures.affects_exit(s["status"]) for s in states),
        "errors": [],
        "boards": states,
    }
    return Outcome(data=data, text=_text(states), notes=notes)
