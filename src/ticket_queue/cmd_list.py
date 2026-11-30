"""``list``: candidates in order (issue #23; docs/interface.md, list, show, why).

Registered in ``cli.HANDLERS`` by name. One read transaction serves the whole output (a refresh
that commits meanwhile changes nothing already read); nothing is written and ticketctl is never
called. The default set is the candidates (eligible tickets an enabled board owns); ``--all`` is
every ticket of the selected pools, ``--skipped`` and ``--claimed`` their live skips and claims
(together: the union). The order is ``ordering.rank`` (the ineligible after the eligible by
deterministic score) unless the query has an ``ORDER BY``.

``list`` always exits 0 (``empty`` is true when nothing matched). ``position`` is relative to the
selected boards' set before the query; ``total`` counts after the query and before ``--limit``.

TODO(#34): ``rerank`` per board is the inactive summary until a re-rank result can be stored.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import boardstate, failures, listquery, readview, render, ticketout
from .cli import Context, Outcome
from .store import Store


def _wanted(ctx: Context, view: readview.View) -> list[Any]:
    args = ctx.args
    if args.all:
        return list(view.ranked)
    if args.skipped or args.claimed:
        return [
            r
            for r in view.ranked
            if (args.skipped and view.of(r).skip is not None)
            or (args.claimed and view.of(r).claim is not None)
        ]
    return [r for r in view.ranked if r.position is not None]


def list_(ctx: Context) -> Outcome:
    cfg = ctx.cfg
    args = ctx.args
    names = readview.select_boards(ctx)
    compiled = listquery.compile_query(ctx)
    now = datetime.now(UTC)
    with Store.open(now=now) as store, store.read() as conn:
        view = readview.load(conn, ctx, now, names)
        counts = view.counts()
        states = [
            boardstate.board_state(conn, cfg, n, now, counts=counts.get(n, boardstate.ZERO))
            for n in names
        ]
        matched = listquery.apply(view, _wanted(ctx, view), compiled)
        shown = matched[: args.limit]
        with_reasons = bool(args.all or args.skipped or args.claimed)
        tickets = [ticketout.ticket_object(conn, ctx, view, r, reasons=with_reasons) for r in shown]
    data: dict[str, Any] = {
        "tickets": tickets,
        "count": len(tickets),
        "total": len(matched),
        "limit": args.limit,
        "empty": not matched,
        "query": None
        if compiled.text is None
        else render.sanitize_line(compiled.text, max_chars=1000),
        "rerank": {
            n: {
                "enabled": cfg.rerank_enabled(n),
                "applied": False,
                "expired": False,
                "made_at": None,
                "age_s": None,
            }
            for n in names
        },  # fmt: skip
        "warnings": compiled.warnings,
        "refreshed_at": {s["board"]: s["refreshed_at"] for s in states},
        "stale": any(s["stale"] for s in states),
        "complete": not any(failures.affects_exit(s["status"]) for s in states),
        "errors": [],
        "boards": states,
    }
    text = "".join(f"{ticketout.list_line(t)}\n" for t in tickets) or "no tickets\n"
    return Outcome(data=data, text=text)
