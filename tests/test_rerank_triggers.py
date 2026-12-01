"""When a re-rank runs (interface.md, Re-rank triggers): the pure decision and the stored state."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ticket_queue.rerank import results, triggers
from ticket_queue.rerank.results import State
from ticket_queue.rerank.triggers import Plan, skip_reason
from ticket_queue.store import Store

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
H1, H2 = "a" * 64, "b" * 64


def plan(**over: object) -> Plan:
    fields: dict[str, object] = {
        "manual": False,
        "named": False,
        "global_enabled": True,
        "board_enabled": True,
        "candidates": 3,
        "input_hash": H1,
        "last_valid_hash": None,
        "state": State(),
        "started_today": 0,
        "min_interval": timedelta(hours=1),
        "daily_limit": 8,
        "now": NOW,
    }
    fields.update(over)
    return Plan(**fields)  # type: ignore[arg-type]


def test_a_fresh_automatic_run_is_allowed() -> None:
    assert skip_reason(plan()) is None


def test_the_global_switch_blocks_everything_even_a_named_manual_run() -> None:
    assert skip_reason(plan(global_enabled=False)) == "rerank_disabled"
    assert skip_reason(plan(global_enabled=False, manual=True, named=True)) == "rerank_disabled"


def test_a_board_that_turned_itself_off_is_skipped_unless_named_by_a_manual_run() -> None:
    assert skip_reason(plan(board_enabled=False)) == "rerank_disabled"
    assert skip_reason(plan(board_enabled=False, manual=True)) == "rerank_disabled"
    assert skip_reason(plan(board_enabled=False, manual=True, named=True)) is None
    assert skip_reason(plan(board_enabled=False, named=True)) == "rerank_disabled"  # auto never


def test_no_candidates_is_skipped_for_every_run() -> None:
    assert skip_reason(plan(candidates=0)) == "no_candidates"
    assert skip_reason(plan(candidates=0, manual=True)) == "no_candidates"


def test_unchanged_input_blocks_an_automatic_run_only() -> None:
    assert skip_reason(plan(last_valid_hash=H1)) == "unchanged"
    assert skip_reason(plan(last_valid_hash=H2)) is None
    assert skip_reason(plan(last_valid_hash=H1, manual=True)) is None


@pytest.mark.parametrize(
    ("ago", "blocked"),
    [
        (timedelta(minutes=59, seconds=59), True),
        (timedelta(hours=1), False),  # the boundary itself is allowed
        (timedelta(hours=2), False),
    ],
)
def test_min_interval_counts_from_the_last_started_run(ago: timedelta, blocked: bool) -> None:
    p = plan(state=State(last_started_at=NOW - ago, last_outcome="ok"))
    assert skip_reason(p) == ("min_interval" if blocked else None)
    assert skip_reason(plan(state=p.state, manual=True)) is None  # manual runs ignore it


@pytest.mark.parametrize(("today", "blocked"), [(7, False), (8, True), (9, True)])
def test_daily_limit_boundaries(today: int, blocked: bool) -> None:
    assert skip_reason(plan(started_today=today)) == ("daily_limit" if blocked else None)
    assert skip_reason(plan(started_today=today, manual=True)) is None


def test_a_failed_run_backs_off_until_its_next_allowed_time() -> None:
    state = State(
        last_started_at=NOW - timedelta(hours=3),
        failures=2,
        next_auto_at=NOW + timedelta(seconds=1),
        last_outcome="failed",
    )
    assert skip_reason(plan(state=state)) == "backoff"
    assert skip_reason(plan(state=state, now=NOW + timedelta(seconds=1))) is None
    assert skip_reason(plan(state=state, manual=True)) is None


def test_the_reasons_are_checked_in_the_documented_order() -> None:
    state = State(
        last_started_at=NOW - timedelta(minutes=1),
        failures=1,
        next_auto_at=NOW + timedelta(hours=1),
    )
    p = plan(state=state, started_today=99, last_valid_hash=H1)
    assert skip_reason(plan(**{**vars(p), "candidates": 0})) == "no_candidates"
    assert skip_reason(p) == "unchanged"
    assert skip_reason(plan(**{**vars(p), "last_valid_hash": None})) == "backoff"
    cooled = State(last_started_at=NOW - timedelta(minutes=1))
    assert skip_reason(plan(**{**vars(p), "last_valid_hash": None, "state": cooled})) == (
        "min_interval"
    )
    old = State(last_started_at=NOW - timedelta(hours=5))
    assert skip_reason(plan(**{**vars(p), "last_valid_hash": None, "state": old})) == "daily_limit"


@pytest.mark.parametrize(
    ("failures", "hours"), [(0, 0), (1, 1), (2, 2), (3, 4), (4, 8), (5, 16), (6, 24), (60, 24)]
)
def test_the_backoff_doubles_up_to_24_hours(failures: int, hours: int) -> None:
    assert results.backoff(failures, timedelta(hours=1)) == timedelta(hours=hours)


def test_a_min_interval_above_24_hours_is_capped_by_the_backoff_rule() -> None:
    assert results.backoff(1, timedelta(days=3)) == timedelta(hours=24)


def test_the_state_round_trips_and_a_damaged_one_reads_as_empty() -> None:
    state = State(
        NOW, 3, NOW + timedelta(hours=4), "failed", "timeout", "0123456789abcdef0123456789abcdef"
    )
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.set_state(tx, "main", state)
            tx.set_meta(results.STATE_PREFIX + "bad", "{not json")
            tx.set_meta(results.STATE_PREFIX + "odd", '{"failures": "x", "last_outcome": 7}')
        with store.read() as conn:
            assert results.get_state(conn, "main") == state
            assert results.get_state(conn, "bad") == State()
            assert results.get_state(conn, "odd") == State()
            assert results.get_state(conn, "never") == State()


def test_started_runs_count_per_local_day() -> None:
    later = NOW + timedelta(days=2)
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)
            results.count_start(tx, NOW)
            results.count_start(tx, later)
        with store.read() as conn:
            assert results.started_today(conn, NOW) == 2
            assert results.started_today(conn, later) == 1
            assert results.started_today(conn, NOW + timedelta(days=9)) == 0


def test_the_backoff_never_overflows() -> None:
    assert results.backoff(40, timedelta(days=2)) == timedelta(hours=24)
    assert results.backoff(10**9, timedelta(hours=1)) == timedelta(hours=24)
    assert results.backoff(10**9, timedelta(0)) == timedelta(0)
    assert results.backoff(31, timedelta(hours=23)) == timedelta(hours=24)


def test_a_stored_instant_far_in_the_future_is_ignored() -> None:
    far = NOW + timedelta(days=30)
    state = State(last_started_at=far, failures=1, next_auto_at=far)
    assert skip_reason(plan(state=state)) is None
    near = NOW + timedelta(hours=24)  # a legitimate backoff ceiling still holds
    assert skip_reason(plan(state=State(failures=1, next_auto_at=near))) == "backoff"
    assert skip_reason(plan(state=State(last_started_at=NOW))) == "min_interval"
    long = timedelta(days=3)
    edge = State(last_started_at=NOW + long)  # exactly max(min_interval, 24h) ahead: kept
    assert skip_reason(plan(state=edge, min_interval=long)) == "min_interval"
    past_edge = State(last_started_at=NOW + long + timedelta(seconds=1))
    assert skip_reason(plan(state=past_edge, min_interval=long)) is None


def test_a_failed_manual_run_leaves_the_backoff_alone() -> None:
    state = State(NOW, 2, NOW + timedelta(hours=1), "failed", "timeout", "r")
    after = triggers.after_failure(state, NOW, timedelta(hours=4), "command_failed", manual=True)
    assert (after.failures, after.next_auto_at) == (2, state.next_auto_at)
    assert (after.last_outcome, after.last_reason) == ("failed", "command_failed")
    auto = triggers.after_failure(state, NOW, timedelta(hours=4), "command_failed", manual=False)
    assert (auto.failures, auto.next_auto_at) == (3, NOW + timedelta(hours=4))
