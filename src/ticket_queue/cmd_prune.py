"""``prune``: remove what retention allows (issue #32; docs/interface.md, Store and Claims).

Registered in ``cli.HANDLERS`` by name. One run is: the housekeeping sweep (looped until done),
then the phases of ``retention`` (old events, the ``dead_grace`` release, dormant pins, rows of
removed boards, orphans, tickets), each in bounded transactions (``retention.BATCH`` rows), then
the leftovers of crashed re-runs (``rerank.sweep``: run directories by lock file, expired
claude-session sessions), then one ``prune`` log record. Nothing is deleted outside a transaction
that re-checks its own condition, so two concurrent prunes, or a prune beside a claim, renewal,
release or refresh, delete and count each row once and never remove a live claim's ticket. An
interrupt rolls back at most the batch in progress; the next run continues.

``--dry-run`` runs the same phases once, unbounded, inside one transaction that is rolled back,
looks at the tmp directory and the session list without changing either, and writes no record.
Hidden tickets are in no count (``retention`` and ``sweep``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from . import logs, manual, render, retention, scratch, statedir
from .cli import Context, Outcome
from .rerank import sweep as rerank_sweep
from .retention import State
from .store import DEFAULT_BUSY_TIMEOUT_MS, Store, Tx

Phase = Callable[[Tx, State, datetime, int], bool]

_LABELS = (
    ("tickets", "tickets"),
    ("member_rows", "member rows"),
    ("rerank_results", "re-rank results"),
    ("events", "events"),
    ("events_expired", "expired events"),
    ("claims_lapsed", "lapsed claims"),
    ("claims_released", "released claims"),
    ("tmp_dirs", "re-rank run directories"),
    ("sessions", "re-rank sessions"),
)


def _now() -> datetime:
    return datetime.now(UTC)


def _loop(store: Store, st: State, phase: Phase, *, stall_guard: bool = False) -> None:
    """Run ``phase`` in one bounded write transaction per call until it has nothing more.

    ``stall_guard`` (for a phase with no cursor) also stops a pass that changed no row, so a
    phase that keeps saying "more" over rows it cannot act on never loops forever.
    """
    while True:
        now = store.now = _now()
        with store.write() as tx:
            before = tx.conn.total_changes
            more = phase(tx, st, now, retention.BATCH)
            stalled = tx.conn.total_changes == before
        if not more or (stall_guard and stalled):
            return


def _run_real(store: Store, st: State) -> None:
    _loop(store, st, retention.sweep_phase, stall_guard=True)
    for phase in retention.PHASES:
        _loop(store, st, phase)


def _run_dry(store: Store, st: State) -> None:
    now = store.now = _now()
    try:
        with store.write() as tx:
            retention.sweep_phase(tx, st, now, retention.UNBOUNDED)
            for phase in retention.PHASES:
                phase(tx, st, now, retention.UNBOUNDED)
            raise manual._DryRun
    except manual._DryRun:
        pass


def _report(ctx: Context, removed: dict[str, int]) -> str:
    parts = [f"{label} {removed[name]}" for name, label in _LABELS if removed[name]]
    if not parts:
        return "dry run: nothing to prune\n" if ctx.dry_run else "nothing to prune\n"
    lead = "dry run: would prune:" if ctx.dry_run else "pruned:"
    return render.sanitize_line(f"{lead} {', '.join(parts)}") + "\n"


def prune(ctx: Context) -> Outcome:
    notes: list[str] = []
    state = statedir.state_directory()
    with Store.open(now=_now(), busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS) as store:
        st = State(ctx)
        (_run_dry if ctx.dry_run else _run_real)(store, st)
        counts = st.counts
        counts.tmp_dirs, tmp_notes = rerank_sweep.sweep_tmp(state, dry_run=ctx.dry_run)
        scratch_dirs, scratch_notes = scratch.sweep(_now(), dry_run=ctx.dry_run)
        counts.tmp_dirs += scratch_dirs
        counts.sessions, session_notes = rerank_sweep.sweep_sessions(
            ctx.cfg, state, _now(), dry_run=ctx.dry_run
        )
        notes = [render.sanitize_line(n) for n in (*tmp_notes, *scratch_notes, *session_notes)]
        if not ctx.dry_run:
            store.now = _now()
            with store.write() as tx:
                tx.append_log(
                    logs.LogFile.from_config(ctx.cfg),
                    {
                        "event": "prune",
                        "actor": "auto:ticket-queue",
                        "actor_source": "system",
                        "decision_ids": list(ctx.decision_ids),
                        "counts": counts.as_dict(),
                    },
                )
    removed = counts.as_dict()
    data: dict[str, Any] = {"dry_run": ctx.dry_run, "removed": removed, "warnings": []}
    return Outcome(data=data, text=_report(ctx, removed), notes=notes)
