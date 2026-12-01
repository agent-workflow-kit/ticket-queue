"""``refresh``: read each selected board's pool through ticketctl and update the store (issue #21).

Registered in ``cli.HANDLERS`` by name. Per selected board, in config order: the board's refresh
lease (never under ``--dry-run``, which writes nothing, the lease row included), the site's
``whoami`` once per site (before that site's first board that holds its lease; a failed ``whoami``
never fails a board), then ``boardrun.run_board`` (hold check, fetch, re-reads, commit or failure
record). A board whose lease a live process holds is reported ``already_running`` and left alone.

Exit 0 when every board that ran refreshed (or was already running); 12 with the normal output
when a selected board ended ``refresh_failed``, ``truncated`` or ``disabled`` (``failures``); an
excluded board is never selected and so never changes the exit code. ``tool_missing`` propagates
as the exit 12 error envelope; the lease is released on every way out, a signal included.

After the boards ran, ``refreshnotify.notify`` decides ``post-refresh`` (a status or error-code
change, the ``hooks.refresh_repeat`` reminder, a claimed ticket's state change) and enqueues its
event in one transaction. Under ``--quiet`` a board failure is printed to stderr
(``Outcome.alerts``) only when it fires that hook; the exit-12 object still prints.
After the boards committed, the re-rank step runs (``cmd_rerank.step``) for every selected board
with ``--rerank`` (a manual run, which also runs a board whose own ``rerank.enabled`` is false when
``--board`` names it) or, with ``rerank.enabled`` and ``rerank.auto``, as an automatic run (only
when the input hash changed, within the interval and daily limit). The ``rerank`` member of the
output lists the per-board results; a failed re-rank never changes the exit code. ``next --refresh``
runs no re-rank (``no_rerank``).
Board rows and member rows of removed, renamed or excluded boards are not deleted here; ``prune``
does it. The housekeeping sweep runs first in its own transaction (never with ``--dry-run``).
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import (
    accounts,
    boardrun,
    boardstate,
    cmd_rerank,
    failures,
    leases,
    logs,
    manual,
    readview,
    refreshnotify,
    render,
)
from .cli import Context, Outcome
from .exitcodes import EXIT_OK, TqError
from .refresh import CommitCounts
from .store import Store
from .store import exists as store_exists


def _now() -> datetime:
    """The command's clock (tests replace it)."""
    return datetime.now(UTC)


@dataclass
class _Ran:
    board: str
    already_running: bool = False
    run: boardrun.BoardRun | None = None


def _select(ctx: Context) -> list[str]:
    cfg = ctx.cfg
    wanted: str | None = ctx.args.board
    if wanted is not None:
        found = cfg.boards.get(wanted)
        if found is None:
            raise TqError("not_found", f"board {wanted} is not configured")
        if not found.enabled:
            raise TqError("not_found", f"board {wanted} is excluded (enabled: false)")
        if ctx.site is not None and found.site != ctx.site:
            raise TqError("not_found", f"board {wanted} is not on site {ctx.site}")
        return [wanted]
    return [
        n for n, b in cfg.boards.items() if b.enabled and (ctx.site is None or b.site == ctx.site)
    ]


def _whoami(ctx: Context, site: str, notes: list[str], open_store: Callable[[], Store]) -> bool:
    """Run ``whoami`` for ``site``; True when an account (fresh or stored) is known after it."""
    with open_store() as store:
        found = accounts.refresh_account(
            store,
            site,
            ticketctl=ctx.cfg.ticketctl,
            refresh=bool(ctx.args.full),
            persist=not ctx.dry_run,
            clock=_now,
        )
    if found.failure is not None and found.account is not None:  # the stored account stands
        notes.append(
            f"whoami failed for site {site}; the stored account is used and may be out of date"
        )
    # no account at all: the boards of the site report me_unknown (boardstate)
    return found.account is not None


def _run_board(
    ctx: Context,
    name: str,
    first: bool,
    log: logs.LogFile,
    done: dict[str, bool],
    notes: list[str],
    open_store: Callable[[], Store],
) -> _Ran:
    cfg = ctx.cfg
    site = cfg.boards[name].site
    assert site is not None  # the config loader fills in the default site or fails

    def go(lease: leases.Lease | None) -> _Ran:
        if site not in done:
            done[site] = _whoami(ctx, site, notes, open_store)
        result = boardrun.run_board(
            board=name,
            site=site,
            cfg=cfg,
            open_store=open_store,
            log=log,
            lease=lease,
            now=_now,
            full=bool(ctx.args.full),
            unowned_claims=first,
            dry_run=ctx.dry_run,
            decision_ids=ctx.decision_ids,
        )
        return _Ran(name, run=result)

    if ctx.dry_run:  # nothing is written, so no lease row either
        return go(None)
    with open_store() as store, leases.held(store, "refresh", name) as lease:
        if lease is None:
            return _Ran(name, already_running=True)
        return go(lease)


def _final_status(ran: _Ran, shown: dict[str, Any]) -> str:
    """The status the board ends in (a dry run reports what a real run would store)."""
    run = ran.run
    if run is not None and run.failure is not None:
        return run.failure.status
    if run is not None and run.commit is not None and run.commit.status is not None:
        return run.commit.status
    return str(shown["status"])


def _entry(ran: _Ran, shown: dict[str, Any], dry_run: bool, me_known: bool) -> dict[str, Any]:
    entry = dict(shown)
    entry["already_running"] = ran.already_running
    if dry_run and me_known:  # a real run stores the account this run's whoami just returned
        entry["warnings"] = [w for w in entry["warnings"] if w["code"] != "me_unknown"]
    run = ran.run
    if run is None:
        return entry
    entry["status"] = _final_status(ran, shown)
    if run.held_for is not None:
        entry["retry_after"] = run.held_for
        return entry
    fetched = run.fetched
    assert fetched is not None
    entry["mode"] = fetched.mode
    entry["fetch"] = fetched.outcome
    entry["pages"] = fetched.pages
    counts = run.commit.counts if run.commit is not None else CommitCounts()
    entry["counts"] = counts.to_json()
    entry["duration_ms"] = run.duration_ms
    if counts.departures_unchecked:
        entry["warnings"] = [
            *entry["warnings"],
            {
                "code": "departures_unchecked",
                "message": f"{counts.departures_unchecked} re-read ticket(s) could not be checked",
                "board": ran.board,
            },
        ]
    if dry_run and run.failure is not None:  # the stored row is unchanged: show what would be
        entry["error"] = run.failure.error_body()
        entry["retry_after"] = run.failure.retry_after_s
        lower = run.failure.lower_error
        if lower is not None:
            entry["lower_error"] = lower
    elif dry_run:  # a real run clears the stored failure, so the entry shows none
        entry.pop("error", None)
        entry.pop("lower_error", None)
        if "retry_after" in entry:
            entry["retry_after"] = None
    return entry


def _line(e: dict[str, Any], dry_run: bool = False) -> str:
    text = _plain_line(e)
    return f"{text} (dry run)" if dry_run else text


def _plain_line(e: dict[str, Any]) -> str:
    if e["already_running"]:
        return f"{e['board']} already running"
    if "fetch" not in e:
        return f"{e['board']} {e['status']} held, retry in {e.get('retry_after')}s"
    cells = [e["board"], e["status"], e["mode"], e["fetch"]]
    counts = e["counts"]
    cells.append(f"fetched={counts['fetched']} upserted={counts['upserted']}")
    if e["fetch"] == "failed" and "error" in e:
        cells.append(str(e["error"].get("message", "")))
    return " ".join(cells)


def _rerank_step(
    ctx: Context, selected: list[str], open_store: Callable[[], Store], log: logs.LogFile
) -> list[Any] | None:
    """The re-rank step after the boards ran, or None when this refresh has none.

    ``--rerank`` is a manual run (it reports ``rerank_disabled`` per board when the global switch
    is off); ``rerank.auto`` on an enabled re-rank is an automatic one; ``next --refresh`` has none.
    """
    if getattr(ctx.args, "no_rerank", False):
        return None
    manual_run = bool(ctx.args.rerank)
    if not manual_run and not (ctx.cfg.rerank.enabled and ctx.cfg.rerank.auto):
        return None
    return cmd_rerank.step(
        ctx, selected, manual_run=manual_run, named=ctx.args.board is not None,
        open_store=open_store, log=log, clock=_now,
    )  # fmt: skip


def refresh(ctx: Context) -> Outcome:
    return run_boards(ctx, _select(ctx))


def run_boards(ctx: Context, selected: list[str]) -> Outcome:
    """Refresh ``selected`` (enabled boards in config order); ``next --refresh`` calls this too.

    ``ctx.args`` needs ``full`` and ``rerank`` (a caller that has no such flags passes a copy
    with both false).
    """
    cfg = ctx.cfg
    log = logs.LogFile.from_config(cfg)
    notes: list[str] = []
    firsts: dict[str | None, str] = {}
    for name in selected:
        firsts.setdefault(cfg.boards[name].site, name)
    done: dict[str, bool] = {}
    # A dry run on a fresh state directory must create nothing, not even the directory: it works
    # on a throwaway store that is deleted when the command ends.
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
        with open_store() as store, store.read() as conn:
            before = refreshnotify.snapshot(conn, selected)
        ran = [
            _run_board(ctx, n, firsts[cfg.boards[n].site] == n, log, done, notes, open_store)
            for n in selected
        ]
        now = _now()
        fired: set[str] = set()
        if not ctx.dry_run:
            with open_store() as store:
                ran_names = [r.board for r in ran if not r.already_running]
                fired = set(refreshnotify.notify(store, cfg, ran_names, before, now).boards)
        reranked = _rerank_step(ctx, selected, open_store, log)
        with open_store() as store, store.read() as conn:
            enabled = [n for n, b in cfg.boards.items() if b.enabled]
            counts = readview.load(conn, ctx, now, enabled).counts()
            shown = [
                boardstate.board_state(
                    conn, cfg, r.board, now, counts=counts.get(r.board, boardstate.ZERO)
                )
                for r in ran
            ]
    finally:
        if scratch is not None:
            scratch.cleanup()
    entries = [
        _entry(r, s, ctx.dry_run, done.get(str(cfg.boards[r.board].site), False))
        for r, s in zip(ran, shown, strict=True)
    ]

    statuses = {
        r.board: str(e["status"])
        for r, e in zip(ran, entries, strict=True)
        if not r.already_running
    }
    exit_code = 12 if failures.refresh_exit(statuses) else EXIT_OK
    bad = [e for e in entries if not e["already_running"] and failures.affects_exit(e["status"])]
    errors: list[dict[str, Any]] = []
    alerts: list[str] = []
    if bad:
        details: dict[str, Any] = {
            "boards": [
                {"board": e["board"], "status": e["status"], "error": e.get("error")} for e in bad
            ]
        }
        lower = next((e["lower_error"] for e in bad if "lower_error" in e), None)
        if lower is not None:
            details["lower_error"] = lower
        errors.append(
            {
                "code": "partial_results",
                "message": f"{len(bad)} board(s) did not refresh completely",
                "reason": None,
                "details": details,
            }
        )
        if ctx.dry_run:
            fired = {
                e["board"]
                for e in bad
                if refreshnotify.fires(
                    before.get(e["board"]), e["status"], (e.get("error") or {}).get("code"),
                    getattr(before.get(e["board"]), "last_notified_at", None), now,
                    cfg.hooks.refresh_repeat,
                )
            }  # fmt: skip
        lines = {
            e["board"]: f"board {e['board']}: {e['status']}"
            + (f": {e['error']['message']}" if "error" in e else "")
            for e in bad
        }
        notes.extend(lines.values())
        alerts.extend(line for name, line in lines.items() if name in fired)

    modes = {e["mode"] for e in entries if "mode" in e}
    mode = None if not modes else (modes.pop() if len(modes) == 1 else "mixed")
    data: dict[str, Any] = {
        "mode": mode,
        "warnings": [],
        "complete": not bad,
        "errors": errors,
        "boards": entries,
        "dry_run": ctx.dry_run,
    }
    if reranked is not None:
        data["rerank"] = [r.result for r in reranked]
        notes.extend(n for r in reranked for n in r.notes)
    text = "".join(f"{render.sanitize_line(_line(e, ctx.dry_run))}\n" for e in entries)
    return Outcome(
        exit_code=exit_code, data=data, text=text, notes=notes, alerts=alerts if ctx.quiet else []
    )
