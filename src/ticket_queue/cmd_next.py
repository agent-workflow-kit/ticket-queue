"""``next`` without a claim: the top eligible ticket, never reserved (issue #24).

Registered in ``cli.HANDLERS`` by name. ``--query`` and the default query are filters only: an
``ORDER BY`` in the user's query is exit 2 ``order_by_not_allowed``, one in ``browse.query`` is
dropped with the ``browse_query_invalid`` warning. The candidates are the eligible tickets the
selected enabled boards own (``readview.load``, the pool of ``list``), in the order of
``ordering.rank``; the first the filter keeps is printed. A hidden ticket is never part of the
view, so it is neither printed nor hinted. With no candidate the exit code is 22 and ``empty`` is
true.

``--refresh`` first refreshes the selected boards that are stale (never refreshed, or older than
``refresh.stale_after``) with the re-rank step off, then reads the committed rows. A refresh that
ended partial with a candidate is still exit 0 with the warning ``refresh_partial``; the per-board
results are in ``refresh``. Without ``--refresh`` nothing is written and ticketctl is never called.

TODO(#27): ``next --claim`` (the live re-check, ``passed_over``, the claim write) replaces the
not-implemented error raised here.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from . import cmd_refresh, listquery, readview, ticketout
from .cli import Context, Outcome
from .exitcodes import EXIT_NO_CANDIDATE, EXIT_OK, TqError
from .store import Store


def _stale_boards(ctx: Context, names: list[str]) -> list[str]:
    now = datetime.now(UTC)
    with Store.open(now=now) as store, store.read() as conn:
        view = readview.load(conn, ctx, now, names)
        return [s["board"] for s in ticketout.board_states(conn, ctx, view, names) if s["stale"]]


def _refresh(ctx: Context, names: list[str]) -> tuple[list[dict[str, Any]], Outcome | None]:
    """Refresh the stale boards among ``names``: (their ``board_state`` entries, the outcome)."""
    stale = _stale_boards(ctx, names)
    if not stale:
        return [], None
    args = argparse.Namespace(**{**vars(ctx.args), "full": False, "rerank": False, "board": None})
    outcome = cmd_refresh.run_boards(replace(ctx, args=args, dry_run=False), stale)
    assert outcome.data is not None
    return list(outcome.data["boards"]), outcome


def next_(ctx: Context) -> Outcome:
    args = ctx.args
    if args.claim:
        raise TqError(
            "not_implemented",
            "ticket-queue next --claim is not implemented yet (tracked by issue #27)",
            details={"command": "next", "issue": 27},
        )
    names = readview.select_boards(ctx)
    compiled = listquery.compile_query(ctx, filters_only=True)
    refreshed: list[dict[str, Any]] | None = None
    notes: list[str] = []
    warnings = list(compiled.warnings)
    errors: list[dict[str, Any]] = []
    if args.refresh:
        refreshed, outcome = _refresh(ctx, names)
        if outcome is not None:
            notes = outcome.notes
            assert outcome.data is not None
            if outcome.exit_code != EXIT_OK:
                errors = list(outcome.data["errors"])
                warnings.append(
                    {
                        "code": "refresh_partial",
                        "message": "a board did not refresh completely; the stored rows were used",
                    }
                )
    now = datetime.now(UTC)
    with Store.open(now=now) as store, store.read() as conn:
        view = readview.load(conn, ctx, now, names)
        candidates = [r for r in view.ranked if r.position is not None]
        matched = listquery.apply(view, candidates, compiled)
        top = matched[0] if matched else None
        obj = None if top is None else ticketout.ticket_object(conn, ctx, view, top)
        states = ticketout.board_states(conn, ctx, view, names)
    fresh = ticketout.freshness(states)
    fresh["errors"] = errors
    data: dict[str, Any] = {
        "empty": obj is None,
        "ticket": obj,
        "claim": None,
        "passed_over": [],
        "refresh": refreshed,
        "warnings": warnings,
        **fresh,
        "boards": states,
        "dry_run": False,
    }
    if obj is None:
        return Outcome(exit_code=EXIT_NO_CANDIDATE, data=data, text="no candidate\n", notes=notes)
    return Outcome(data=data, text=f"{ticketout.list_line(obj)}\n", notes=notes)
