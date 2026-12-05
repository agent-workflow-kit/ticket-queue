"""One board's re-rank run: select, decide, run the slot, validate, store or fall back (issue #34).

``run_board`` is what ``rerank`` and the re-rank step of ``refresh`` call for each board. Under the
board's ``rerank`` lease (never with ``--dry-run``, which writes nothing, the lease row included):

1. read the deterministic pool (``readview.load(rerank=False)``: hidden tickets are not in it, so
   they are in no input, hash, log or count) and select the candidates (``rerank.apply.select``);
2. prepare the input hash (goals, epics, plugin directory or argv; the effective marker for the
   bundled slot only, since a command is validated with none) and let
   ``rerank.triggers.skip_reason`` decide; a skipped automatic run is logged ``rerank_skipped``;
3. build and fit the input document (an ``input_invalid`` ends the run before it starts);
4. count the run as started (its own committed transaction: a crash still counts), run the slot;
5. in one write transaction: a valid output is stored (one result per board) and logged ``ok``; a
   failure of any kind (``CommandFailure``, ``DocumentError``, a launch problem) deletes the board's
   stored result, backs the automatic runs off, logs ``rerank`` with ``outcome: failed`` and
   enqueues ``post-rerank``, so the event is atomic with the record.

A failure never fails the command that triggered it: the deterministic order simply stays.

The slot is the custom ``rerank.command`` (``runner``) or, with none, the bundled claude-session run
(``bundled``). Each re-rank sweeps the leftovers of crashed runs after taking its lease
(``rerank.sweep``): the run directories whose lock is free first, the expired sessions just before
the run is counted as started (a skipped run sweeps no sessions).
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import (
    grammars,
    inputfile,
    leases,
    logs,
    outbox,
    plugin_check,
    readview,
    refresh,
    scratch,
)
from ..cli import Context
from ..exitcodes import TqError
from ..store import Store, Tx
from . import apply as rerank_apply
from . import bundled, results, runner, triggers
from . import sweep as rerank_sweep
from .errors import DocumentError
from .input_doc import build_input, fit_input, input_hash
from .runner import CommandFailure


@dataclass
class BoardResult:
    """The ``rerank_result`` of one board and what the caller needs besides it."""

    result: dict[str, Any]
    input: dict[str, Any] | None = None  # the (fitted) input document of a dry run
    notes: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.result["outcome"] == "failed"


@dataclass(frozen=True)
class _Prepared:
    goals: str
    epics: list[str]
    plugin_dir: Path | None  # the directory checked here; the run uses it, never another check
    plugin_hash: str | None
    marker: str | None
    input_hash: str


class _Unprepared(Exception):
    """The input hash could not be made (a bad goals file, plugin or marker): a failed run."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _goals(ctx: Context, name: str) -> str:
    board = ctx.cfg.boards[name]
    if board.goals_file is None:
        return board.goals
    base = ctx.cfg.config_dir or Path()
    try:
        return inputfile.read_text_file(
            base / board.goals_file, cap=inputfile.GOALS_CAP, what=f"boards.{name}.goals_file"
        )
    except TqError as err:
        raise _Unprepared("input_invalid", "the board's goals_file cannot be read") from err


def _prepare(ctx: Context, name: str, keys: list[str]) -> _Prepared:
    cfg = ctx.cfg
    rr = cfg.rerank
    goals = _goals(ctx, name)
    epics = list(cfg.boards[name].prioritized_epics)
    plugin_dir: Path | None = None
    plugin_hash: str | None = None
    marker: str | None = None
    if rr.command is None:  # the bundled implementation: its plugin directory and marker
        try:
            plugin_dir = plugin_check.check_launch_dir(rr)
            plugin_hash = plugin_check.plugin_dir_hash(plugin_dir)
            marker = plugin_check.effective_marker(rr)
        except plugin_check.LaunchFailed as err:
            raise _Unprepared("launch_failed", str(err)) from err
    # A command is validated with no marker (``runner``), so none is hashed for it: marker stays
    # None, whatever the bundled marker file or ``rerank.marker`` say.
    try:
        digest = input_hash(
            rr, keys=keys, goals=goals, prioritized_epics=epics, plugin_hash=plugin_hash,
            marker=marker,
        )  # fmt: skip
    except DocumentError as err:
        raise _Unprepared(err.reason, str(err)) from err
    return _Prepared(goals, epics, plugin_dir, plugin_hash, marker, digest)


def _result(board: str, outcome: str, reason: str | None, **more: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"board": board, "outcome": outcome, "reason": reason}
    out.update(more)
    return out


def skipped(board: str, reason: str) -> dict[str, Any]:
    """The ``rerank_result`` of a board whose run was blocked before anything was read."""
    return _result(board, "skipped", reason)


_SKIP_NOTES = {
    "max_cost_unknown": (
        "automatic re-rank paused until the next local day: a run started today has no recorded "
        "cost (failed, still running, or a custom rerank.command). Raising rerank.max_cost does "
        "not lift it; removing the cap does. A manual `rerank` runs regardless but does not "
        "clear the block."
    ),
    "max_cost": (
        "today's recorded cost reached rerank.max_cost; automatic re-rank resumes at the next "
        "local day (or raise or remove the cap); `rerank` runs manually."
    ),
}


def _skip_result(
    board: str, reason: str, prepared: _Prepared | None, candidates: int, notes: list[str]
) -> BoardResult:
    if reason in _SKIP_NOTES:
        notes = [*notes, f"re-rank of board {board} skipped: {_SKIP_NOTES[reason]}"]
    return BoardResult(
        _result(
            board,
            "skipped",
            reason,
            input_hash=None if prepared is None else prepared.input_hash,
            candidates=candidates,
        ),
        notes=notes,
    )


def _log_skip(ctx: Context, tx: Tx, log: logs.LogFile, board: str, reason: str) -> None:
    tx.append_log(
        log,
        {
            "event": "rerank_skipped",
            "actor": refresh.ACTOR,
            "actor_source": refresh.ACTOR_SOURCE,
            "decision_ids": list(ctx.decision_ids),
            "board": board,
            "reason": reason,
        },
    )


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)


def _log_fields(
    ctx: Context, board: str, fields: dict[str, Any], event_id: str | None
) -> dict[str, Any]:
    return {
        **({"event_id": event_id} if event_id else {}),
        "event": "rerank",
        "actor": refresh.ACTOR,
        "actor_source": refresh.ACTOR_SOURCE,
        "decision_ids": list(ctx.decision_ids),
        "board": board,
        **fields,
    }


def run_board(
    ctx: Context,
    board: str,
    *,
    manual: bool,
    named: bool,
    open_store: Callable[[], Store],
    log: logs.LogFile,
    clock: Callable[[], datetime],
) -> BoardResult:
    """Run (or skip, or dry-run) the re-rank of ``board``; see the module docstring."""
    if ctx.dry_run:  # nothing is written, so no lease row either
        with open_store() as store:
            return _run(ctx, board, store, None, manual, named, log, clock)
    with open_store() as store, leases.held(store, "rerank", board) as lease:
        if lease is None:
            return BoardResult(_result(board, "already_running", None))
        return _run(ctx, board, store, lease, manual, named, log, clock)


def _run(
    ctx: Context,
    board: str,
    store: Store,
    lease: leases.Lease | None,
    manual: bool,
    named: bool,
    log: logs.LogFile,
    clock: Callable[[], datetime],
) -> BoardResult:
    cfg = ctx.cfg
    rr = cfg.rerank
    notes: list[str] = []
    if lease is not None:
        _, tmp_notes = rerank_sweep.sweep_tmp(store.directory)
        notes.extend(tmp_notes)
        scratch.sweep(clock())  # its notes belong to prune only (D-32); never raises
    now = clock()
    with store.read() as conn:
        view = readview.load(conn, ctx, now, [board], rerank=False)
        stored = results.latest(conn, board)
        state = results.get_state(conn, board)
        today = results.started_today(conn, now)
        spent, unknown = results.cost_state(conn, now)
    owned = [r.candidate for r in view.ranked if r.candidate.board == board]
    chosen = rerank_apply.select(owned, cfg.resolve("rerank.top_n", board=board))
    keys = [c.ticket.key for c in chosen]
    prepared: _Prepared | None = None
    unprepared: _Unprepared | None = None
    if cfg.rerank.enabled and chosen:
        try:
            prepared = _prepare(ctx, board, keys)
        except _Unprepared as err:
            unprepared = err
    plan = triggers.Plan(
        manual=manual,
        named=named,
        global_enabled=rr.enabled,
        board_enabled=cfg.boards[board].rerank.enabled is not False,
        candidates=len(chosen),
        input_hash=None if prepared is None else prepared.input_hash,
        last_valid_hash=(
            stored.input_hash if stored is not None and not stored.expired(now) else None
        ),
        state=state,
        started_today=today,
        min_interval=grammars.parse_duration(rr.min_interval, "rerank.min_interval"),
        daily_limit=rr.daily_limit,
        now=now,
        max_cost_micro=results.cap_micro(rr.max_cost),
        cost_spent_micro=spent,
        cost_unknown=unknown,
    )
    reason = triggers.skip_reason(plan)
    if reason is not None:
        if not manual and not ctx.dry_run:
            assert lease is not None
            with store.write() as tx:
                lease.assert_held(tx)
                _log_skip(ctx, tx, log, board, reason)
        return _skip_result(board, reason, prepared, len(chosen), notes)

    run_id = secrets.token_hex(16)
    started = time.monotonic()
    digest = None if prepared is None else prepared.input_hash
    doc: dict[str, Any] | None = None
    dropped: list[str] = []
    failure: tuple[str, dict[str, Any]] | None = None  # (reason, log fields)
    if unprepared is not None or prepared is None:
        reason_text = "input_invalid" if unprepared is None else unprepared.reason
        failure = (reason_text, _failed_fields(reason_text, run_id, started, 0))
    else:
        try:
            doc = build_input(
                run_id=run_id,
                board=board,
                goals=prepared.goals,
                prioritized_epics=prepared.epics,
                candidates=chosen,
                description_chars=rr.description_chars,
                now=now,
            )
            doc, dropped = fit_input(doc)
        except DocumentError as err:  # an input over its limits: the command is never started
            failure = (err.reason, _failed_fields(err.reason, run_id, started, 0))

    base = {"input_hash": digest, "candidates": len(chosen)}
    if ctx.dry_run:
        if failure is not None:
            return BoardResult(_result(board, "failed", failure[0], run_id=run_id, **base))
        return BoardResult(
            _result(board, "dry_run", None, run_id=run_id, candidates_dropped=len(dropped), **base),
            input=doc,
            notes=notes,
        )

    assert lease is not None
    if failure is None:
        assert doc is not None and prepared is not None
        # the expired sessions of dead runs go just before a run starts: not for a skipped run
        _, session_notes = rerank_sweep.sweep_sessions(cfg, store.directory, now)
        notes.extend(session_notes)
        with store.write() as tx:  # the run counts as started, whatever happens next
            lease.assert_held(tx)
            at = clock()
            # the limits are checked again here, in the transaction that counts the start: boards
            # running at once cannot all pass a check made before. A manual run has none.
            blocked = results.try_start_reason(
                tx,
                at,
                None if manual else plan.daily_limit,
                None if manual else plan.max_cost_micro,
            )
            if blocked is not None:
                _log_skip(ctx, tx, log, board, blocked)
                return _skip_result(board, blocked, prepared, len(chosen), notes)
            state = triggers.started(state, at, run_id)
            results.set_state(tx, board, state)
        try:
            outcome = _run_slot(ctx, doc, store.directory, prepared, clock(), len(dropped))
        except CommandFailure as err:
            failure = (err.reason, err.log_fields())
            notes.append(f"re-rank of board {board} failed: {err.reason}")
        except DocumentError as err:
            failure = (err.reason, _failed_fields(err.reason, run_id, started, len(dropped)))
            notes.append(f"re-rank of board {board} failed: {err.reason}")
        else:
            done = clock()
            sandbox_active = getattr(outcome, "sandbox_active", None)
            cost_usd = getattr(outcome, "cost_usd", None)
            with store.write() as tx:
                lease.assert_held(tx)
                results.save(
                    tx, board, prepared.input_hash, run_id, outcome.output,
                    now=done, ttl=grammars.parse_duration(rr.ttl, "rerank.ttl"),
                    sandbox_active=sandbox_active, duration_ms=outcome.duration_ms,
                    cost_usd=cost_usd,
                )  # fmt: skip
                results.set_state(tx, board, triggers.after_success(state, run_id))
                if cost_usd is not None:  # counted under the day the run started
                    results.record_cost(tx, at, cost_usd)
                # the slot got the fitted document, so only this run knows what was dropped
                fields = {**outcome.log_fields(), "candidates_dropped": len(dropped)}
                tx.append_log(log, _log_fields(ctx, board, fields, None))
            return BoardResult(
                _result(
                    board, "ok", None, run_id=run_id,
                    candidates_dropped=len(dropped), duration_ms=outcome.duration_ms,
                    cost_usd=cost_usd, sandbox_active=sandbox_active, **base,
                ),
                notes=notes,
            )  # fmt: skip
    else:
        notes.append(f"re-rank of board {board} failed: {failure[0]}")

    reason_text, fields = failure
    done = clock()
    with store.write() as tx:
        lease.assert_held(tx)
        results.delete_board(tx, board)
        wait = results.backoff(state.failures + 1, plan.min_interval)
        failed_state = triggers.after_failure(state, done, wait, reason_text, manual=manual)
        results.set_state(tx, board, failed_state)
        fire = outbox.wanted(cfg.hooks, "post-rerank")
        event_id = outbox.new_event_id() if fire else None
        tx.append_log(log, _log_fields(ctx, board, fields, event_id))
        if event_id is not None:
            outbox.enqueue_rerank_failed(
                tx, cfg.hooks, event_id, board=board, reason=reason_text, run_id=run_id
            )
    return BoardResult(
        _result(
            board, "failed", reason_text, run_id=run_id,
            candidates_dropped=fields["candidates_dropped"], duration_ms=fields["duration_ms"],
            cost_usd=None, sandbox_active=None, **base,
        ),
        notes=notes,
    )  # fmt: skip


def _failed_fields(reason: str, run_id: str, started: float, dropped: int) -> dict[str, Any]:
    return {
        "outcome": "failed",
        "reason": reason,
        "run_id": run_id,
        "duration_ms": _ms(started),
        "candidates_dropped": dropped,
    }


def _run_slot(
    ctx: Context,
    doc: dict[str, Any],
    state: Path,
    prepared: _Prepared,
    now: datetime,
    dropped: int,
) -> runner.CommandResult:
    """Run the slot: the custom command, or the bundled claude-session run."""
    rr = ctx.cfg.rerank
    if rr.command is not None:
        return runner.run_command(rr, doc, dropped=dropped)
    assert prepared.plugin_dir is not None  # the bundled slot always prepares its directory
    return bundled.run(
        ctx.cfg, doc, state=state, plugin_dir=prepared.plugin_dir, marker=prepared.marker,
        now=now, plugin_hash=prepared.plugin_hash, dropped=dropped,
    )  # fmt: skip
