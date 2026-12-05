"""``show KEY``: one stored ticket with its verdicts and state (issue #23).

Registered in ``cli.HANDLERS`` by name. Reads the store only (never ticketctl), in one read
transaction. The key is ``KEY`` or ``site:KEY`` (an alias resolves); a key stored on several sites
without a site is exit 21; a key in no store is exit 10 with ``details.boards``; a hidden ticket is
exit 20 ``refused`` (reason ``hidden``) and never described. A ticket in no pool is shown with the
built-in default rules and has no board, score or position. ``show`` is the only command that
prints the description.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import manual, readview, ticketout
from .cli import Context, Outcome
from .exitcodes import TqError
from .ordering import Ranked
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


def locate(
    conn: sqlite3.Connection, ctx: Context, now: datetime, arg: str
) -> tuple[readview.View, Ranked, list[str]]:
    """The one stored ticket ``arg`` names, evaluated, and the boards whose freshness describes it.

    Shared by ``show`` and ``why``: not found is exit 10, an ambiguous key exit 21, a hidden ticket
    exit 20 ``refused`` (never described: not even its title or pin is read).
    """
    cfg = ctx.cfg
    site, key = manual._split(arg, ctx)
    enabled = [n for n, b in cfg.boards.items() if b.enabled]
    found = manual._find_ticket(conn, site, key)
    if not found:
        raise _not_found(ctx, key)
    view = readview.load(conn, ctx, now, enabled, extra=found)
    # a row that cannot be read is no ticket: as for a key nothing stores (D-34)
    found = [f for f in found if f not in view.unreadable]
    if not found:
        raise _not_found(ctx, key)
    visible = [f for f in found if f not in view.hidden]  # a hidden candidate is never named
    if not visible:
        raise TqError(
            "refused", f"{key} is hidden", reason="hidden", details={"key": key}
        )  # only the key as typed: a canonical key behind an alias is never named
    chosen = manual._one(key, visible)
    assert chosen is not None
    ranked = view.find(*chosen)
    assert ranked is not None
    owner = ranked.candidate.board
    names = (
        [owner]
        if owner is not None
        else [n for n in enabled if cfg.boards[n].site == ranked.candidate.ticket.site]
    )
    return view, ranked, names


def show(ctx: Context) -> Outcome:
    now = datetime.now(UTC)
    with Store.open(now=now) as store, store.read() as conn:
        view, ranked, names = locate(conn, ctx, now, ctx.args.key)
        obj = ticketout.ticket_object(conn, ctx, view, ranked, full=True)
        states = ticketout.board_states(conn, ctx, view, names)
    data: dict[str, Any] = {
        "ticket": obj,
        "warnings": readview.unreadable_warnings(view),
        **ticketout.freshness(states),
    }
    return Outcome(
        data=data,
        text=ticketout.show_text(obj, data["refreshed_at"]),
        notes=readview.unreadable_note(view),
    )
