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

``--claim`` keeps the same candidate list and hands it to ``nextclaim.scan`` (the live re-check, the
``passed_over`` list, the scan limit and the claim write); the output is the same object with
``claim`` set, ``passed_over`` filled and ``dry_run`` echoed. With no claim it is exit 22 and, when
the scan stopped at ``claim.scan_limit`` with candidates left, the warning ``scan_limit_reached``.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from . import (
    claims,
    cmd_refresh,
    listquery,
    manual,
    nextclaim,
    readview,
    render,
    ticketout,
    ticketstore,
)
from .cli import Context, Outcome
from .exitcodes import EXIT_NO_CANDIDATE, EXIT_OK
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
    args = argparse.Namespace(
        **{**vars(ctx.args), "full": False, "rerank": False, "no_rerank": True, "board": None}
    )
    outcome = cmd_refresh.run_boards(replace(ctx, args=args), stale)
    assert outcome.data is not None
    return list(outcome.data["boards"]), outcome


def next_(ctx: Context) -> Outcome:
    args = ctx.args
    ttl_s = claims.requested_ttl_s(ctx, args.ttl) if args.claim else None  # exit 2 before reads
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
    if args.claim:
        return _claim(ctx, names, compiled, ttl_s, warnings, errors, refreshed, notes)
    now = datetime.now(UTC)
    with Store.open(now=now) as store, store.read() as conn:
        view = readview.load(conn, ctx, now, names)
        candidates = list(view.head)
        matched = listquery.apply(view, candidates, compiled)
        top = matched[0] if matched else None
        obj = None if top is None else ticketout.ticket_object(conn, ctx, view, top)
        states = ticketout.board_states(conn, ctx, view, names)
        notes = [*notes, *readview.unreadable_note(view)]
        warnings = [*warnings, *readview.unreadable_warnings(view)]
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


def _claim(
    ctx: Context,
    names: list[str],
    compiled: Any,
    ttl_s: int | None,
    warnings: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    refreshed: list[dict[str, Any]] | None,
    notes: list[str],
) -> Outcome:
    with Store.open(now=datetime.now(UTC)) as store:
        manual._sweep_first(ctx, store, store.now)
        now = datetime.now(UTC)
        store.now = now
        with store.read() as conn:
            view = readview.load(conn, ctx, now, names)
            ranked = list(view.head)
            matched = listquery.apply(view, ranked, compiled)
            notes = [*notes, *readview.unreadable_note(view)]
            warnings = [*warnings, *readview.unreadable_warnings(view)]
            order = [
                nextclaim.Candidate(
                    r.candidate.ticket.site,
                    r.candidate.ticket.key,
                    tuple(
                        ticketstore.requested_keys(
                            conn, r.candidate.ticket.site, r.candidate.ticket.key
                        )
                    ),
                )
                for r in matched
            ]
        result = nextclaim.scan(ctx, store, order, names, ttl_s)
        warnings = [*warnings, *result.warnings]
        notes = [*notes, *(w["message"] for w in result.warnings)]
        if result.claimed is None:
            now = datetime.now(UTC)
            with store.read() as conn:
                view = readview.load(conn, ctx, now, names)
                states = ticketout.board_states(conn, ctx, view, names)
            if result.examined >= ctx.cfg.claim.scan_limit and result.unexamined > 0:
                warnings.append(
                    {
                        "code": "scan_limit_reached",
                        "message": f"{result.examined} candidates were examined (claim.scan_limit)",
                    }
                )
        else:
            states = result.claimed["states"]
    fresh = ticketout.freshness(states)
    fresh["errors"] = errors
    claimed = result.claimed
    data: dict[str, Any] = {
        "empty": claimed is None,
        "ticket": None if claimed is None else claimed["ticket"],
        "claim": None if claimed is None else claimed["claim"],
        "passed_over": result.passed_over,
        "refresh": refreshed,
        "warnings": warnings,
        **fresh,
        "boards": states,
        "dry_run": ctx.dry_run,
    }
    if claimed is None:
        return Outcome(exit_code=EXIT_NO_CANDIDATE, data=data, text="no candidate\n", notes=notes)
    c = claimed["claim"]
    title = claimed["ticket"].get("title")
    line = "claimed" if not ctx.dry_run else "would claim"
    line += f" {c['key']}"
    if isinstance(title, str) and title:
        line += f" {render.sanitize_line(title, max_chars=80)}"
    line += f" until {c['expires_at']}"
    if ctx.dry_run:
        line = "dry run: " + line
    return Outcome(data=data, text=render.sanitize_line(line) + "\n", notes=notes)
