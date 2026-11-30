"""``show KEY``: one stored ticket with its verdicts and state (issue #23).

Registered in ``cli.HANDLERS`` by name. Reads the store only (never ticketctl), in one read
transaction. The key is ``KEY`` or ``site:KEY`` (an alias resolves); a key stored on several sites
without a site is exit 21; a key in no store is exit 10 with ``details.boards``; a hidden ticket is
exit 20 ``refused`` (reason ``hidden``) and never described. A ticket in no pool is shown with the
built-in default rules and has no board, score or position. ``show`` is the only command that
prints the description.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import boardstate, failures, manual, readview, ticketout
from .cli import Context, Outcome
from .exitcodes import TqError
from .store import Store


def _not_found(ctx: Context, key: str) -> TqError:
    boards = [
        {"board": n, "site": b.site, "source": b.source.model_dump(exclude_none=True)}
        for n, b in ctx.cfg.boards.items()
    ]
    return TqError(
        "not_found",
        f"{key} is in no pool: nothing stored holds it",
        details={"key": key, "boards": boards},
    )


def show(ctx: Context) -> Outcome:
    cfg = ctx.cfg
    site, key = manual._split(ctx.args.key, ctx)
    now = datetime.now(UTC)
    enabled = [n for n, b in cfg.boards.items() if b.enabled]
    with Store.open(now=now) as store, store.read() as conn:
        found = manual._one(key, manual._find_ticket(conn, site, key))
        if found is None:
            raise _not_found(ctx, key)
        view = readview.load(conn, ctx, now, enabled, extra=[found])
        ranked = view.find(*found)
        if ranked is None:  # dropped by the hidden rule
            raise TqError(
                "refused", f"{found[1]} is hidden", reason="hidden", details={"key": found[1]}
            )
        obj = ticketout.ticket_object(conn, ctx, view, ranked, full=True)
        owner = ranked.candidate.board
        names = [owner] if owner is not None else enabled
        counts = view.counts()
        states = [
            boardstate.board_state(conn, cfg, n, now, counts=counts.get(n, boardstate.ZERO))
            for n in names
        ]
    data: dict[str, Any] = {
        "ticket": obj,
        "warnings": [],
        "refreshed_at": {s["board"]: s["refreshed_at"] for s in states},
        "stale": any(s["stale"] for s in states),
        "complete": not any(failures.affects_exit(s["status"]) for s in states),
        "errors": [],
    }
    return Outcome(data=data, text=ticketout.show_text(obj, data["refreshed_at"]))
