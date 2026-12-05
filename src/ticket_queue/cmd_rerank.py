"""``rerank``: run the model re-rank now (issue #34), and the re-rank step of ``refresh``.

Registered in ``cli.HANDLERS`` by name. ``rerank [--board B] [--dry-run]`` runs a manual re-rank
for the selected boards, in config order, each under its own ``rerank`` lease
(``rerank.execute.run_board``). The housekeeping sweep runs first (``sweep.run``), in its own
transaction, before any ticket is read (never with ``--dry-run``).

- the global ``rerank.enabled`` false: exit 20 ``refused``, reason ``rerank_disabled``;
- a board whose own ``rerank.enabled`` is false is skipped with ``rerank_disabled`` unless
  ``--board`` names it;
- a manual run ignores ``min_interval``, ``daily_limit``, ``max_cost``, the backoff and an
  unchanged input, and counts toward them;
- ``--dry-run`` prints the input document that would be given to the command (``inputs``) and
  calls nothing and stores nothing;
- some boards failed: exit 12 with the normal output; every board that ran (a skipped board did
  not) failed: exit 12 with the error envelope ``rerank_failed`` (``details.results``).

``step`` is the same run for ``refresh`` (``--rerank``, or ``rerank.auto``): it never changes the
refresh's exit code and returns the ``rerank`` member of the refresh output.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import logs, manual, readview, render, ticketout
from .cli import Context, Outcome
from .exitcodes import EXIT_OK, TqError
from .rerank import execute
from .store import Store
from .store import exists as store_exists


def _now() -> datetime:
    """The command's clock (tests replace it)."""
    return datetime.now(UTC)


def step(
    ctx: Context,
    boards: list[str],
    *,
    manual_run: bool,
    named: bool,
    open_store: Callable[[], Store],
    log: logs.LogFile,
    clock: Callable[[], datetime],
) -> list[execute.BoardResult]:
    """Run the re-rank of ``boards`` in order (the caller has swept and checked the global switch).

    With the global ``rerank.enabled`` false every board is reported skipped ``rerank_disabled``
    and nothing is read or written.
    """
    out: list[execute.BoardResult] = []
    for name in boards:
        if not ctx.cfg.rerank.enabled:
            out.append(execute.BoardResult(execute.skipped(name, "rerank_disabled")))
            continue
        out.append(
            execute.run_board(
                ctx, name, manual=manual_run, named=named, open_store=open_store, log=log,
                clock=clock,
            )
        )  # fmt: skip
    return out


def _line(r: dict[str, Any], dry_run: bool) -> str:
    cells = [r["board"], r["outcome"]]
    if r.get("reason"):
        cells.append(str(r["reason"]))
    if r.get("candidates") is not None and r["outcome"] in ("ok", "failed", "dry_run"):
        cells.append(f"candidates={r['candidates']}")
    text = " ".join(cells)
    return f"{text} (dry run)" if dry_run else text


def rerank(ctx: Context) -> Outcome:
    cfg = ctx.cfg
    names = readview.select_boards(ctx)
    if not cfg.rerank.enabled:
        raise TqError(
            "refused",
            "the re-rank is switched off (rerank.enabled is false)",
            reason="rerank_disabled",
        )
    named = ctx.args.board is not None
    log = logs.LogFile.from_config(cfg)
    scratch = (
        tempfile.TemporaryDirectory(prefix="tq-dry-run-")
        if ctx.dry_run and not store_exists()
        else None
    )
    scratch_dir = Path(scratch.name) if scratch is not None else None

    def open_store() -> Store:
        return Store.open(scratch_dir, now=_now())

    try:
        if not ctx.dry_run:
            with open_store() as store:
                manual._sweep_first(ctx, store, store.now)
        ran = step(
            ctx, names, manual_run=True, named=named, open_store=open_store, log=log, clock=_now
        )
        now = _now()
        with open_store() as store, store.read() as conn:
            enabled = [n for n, b in cfg.boards.items() if b.enabled]
            view = readview.load(conn, ctx, now, enabled)
            shown = ticketout.board_states(conn, ctx, view, names)
            unreadable = readview.unreadable_note(view)
            unreadable_warns = readview.unreadable_warnings(view)
    finally:
        if scratch is not None:
            scratch.cleanup()
    results = [r.result for r in ran]
    failed = [r.result for r in ran if r.failed]
    attempted = [r for r in ran if r.result["outcome"] in ("ok", "failed")]
    if failed and len(failed) == len(attempted):  # a skipped board is not a failure
        raise TqError(
            "rerank_failed",
            f"the re-rank failed for {len(failed)} board(s)",
            details={"results": results},
        )
    errors: list[dict[str, Any]] = []
    if failed:
        errors.append(
            {
                "code": "rerank_failed",
                "message": f"the re-rank failed for {len(failed)} of {len(ran)} board(s)",
                "reason": None,
                "details": {"results": failed},
            }
        )
    data: dict[str, Any] = {
        "results": results,
        "warnings": unreadable_warns,
        "complete": not failed,
        "errors": errors,
        "boards": shown,
        "dry_run": ctx.dry_run,
    }
    if ctx.dry_run:
        data["inputs"] = [r.input for r in ran if r.input is not None]
    text = "".join(f"{render.sanitize_line(_line(r, ctx.dry_run))}\n" for r in results)
    notes = [*(n for r in ran for n in r.notes), *unreadable]
    return Outcome(exit_code=12 if failed else EXIT_OK, data=data, text=text, notes=notes)
