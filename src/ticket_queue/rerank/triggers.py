"""When a re-rank runs (docs/interface.md, Re-rank triggers): the decision, as a pure function.

A manual run (``rerank``, ``refresh --rerank``) is never blocked by ``min_interval``,
``daily_limit``, the backoff or an unchanged input hash; it is skipped only when the re-rank is
switched off for the board or the board has no candidates. An automatic run (``rerank.auto`` on a
refresh) is skipped, the first matching reason in this order, when:

``rerank_disabled`` (the global switch, or the board's own, is off), ``no_candidates``,
``unchanged`` (the input hash equals the last valid, unexpired result's), ``backoff`` (a failed
run's wait has not passed), ``min_interval`` (the last started run is too recent) or
``daily_limit`` (the runs started today reached the limit), ``max_cost`` (``rerank.max_cost`` is set
and the day's recorded cost reached it) or ``max_cost_unknown`` (it is set and a run started today
has no recorded cost). A stored instant more than
``max(min_interval, 24 h)`` ahead of now is ignored.

The comparison at each boundary is inclusive for the run: a run exactly ``min_interval`` after the
last start, or exactly at ``next_auto_at``, is allowed; one more run than ``daily_limit`` is not.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .results import BACKOFF_CAP, State


@dataclass(frozen=True)
class Plan:
    manual: bool
    named: bool  # the user named this board with --board (a manual run overrides the board's off)
    global_enabled: bool
    board_enabled: bool
    candidates: int
    input_hash: str | None  # None: the input could not be prepared (a failure, not a skip)
    last_valid_hash: str | None  # the board's last valid, unexpired result's hash
    state: State
    started_today: int
    min_interval: timedelta
    daily_limit: int
    now: datetime
    max_cost_micro: int | None = None  # rerank.max_cost; None: no cap
    cost_spent_micro: int = 0  # recorded cost of the local day's runs
    cost_unknown: int = 0  # the day's started runs with no recorded cost (in flight included)


def skip_reason(plan: Plan) -> str | None:
    """The ``rerank_skip_reason`` that blocks the run, or None when it may run."""
    if not plan.global_enabled or not (plan.board_enabled or (plan.manual and plan.named)):
        return "rerank_disabled"
    if plan.candidates < 1:
        return "no_candidates"
    if plan.manual:
        return None
    if plan.input_hash is not None and plan.last_valid_hash == plan.input_hash:
        return "unchanged"
    state = plan.state
    # A stored instant further ahead than any wait can be (a clock that jumped and was corrected)
    # would block automatic runs for good: it is ignored.
    horizon = plan.now + max(plan.min_interval, BACKOFF_CAP)
    next_auto = state.next_auto_at
    if next_auto is not None and next_auto <= horizon and plan.now < next_auto:
        return "backoff"
    last = state.last_started_at
    if last is not None and last <= horizon and plan.now < last + plan.min_interval:
        return "min_interval"
    if plan.started_today >= plan.daily_limit:
        return "daily_limit"
    if plan.max_cost_micro is not None:
        if plan.cost_spent_micro >= plan.max_cost_micro:
            return "max_cost"
        if plan.cost_unknown > 0:
            return "max_cost_unknown"
    return None


def after_failure(
    state: State, now: datetime, wait: timedelta, reason: str, *, manual: bool
) -> State:
    """The state after a failed run that started at ``state.last_started_at``.

    Only a failed automatic run backs off; a failed manual run records the outcome and leaves the
    failure count and the next allowed attempt as they were.
    """
    if manual:
        return State(
            state.last_started_at,
            state.failures,
            state.next_auto_at,
            "failed",
            reason,
            state.last_run_id,
        )
    return State(
        state.last_started_at,
        state.failures + 1,
        now + wait,
        "failed",
        reason,
        state.last_run_id,
    )


def after_success(state: State, run_id: str | None) -> State:
    return State(state.last_started_at, 0, None, "ok", None, run_id)


def started(state: State, now: datetime, run_id: str | None) -> State:
    """The state when a run starts (it counts toward ``min_interval`` whatever happens next)."""
    return State(
        now, state.failures, state.next_auto_at, state.last_outcome, state.last_reason, run_id
    )
