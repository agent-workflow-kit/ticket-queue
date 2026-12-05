"""``rerank.max_cost``: the per-local-day dollar gate on automatic re-runs (issue #48, D-39).

The cost of a run is recorded in micro-dollars (rounded up) under the start day; the gate blocks an
automatic run when the day's recorded cost reached the cap, or when any run started that day has no
recorded cost. Everything uses the custom-command slot with a patched result that carries a cost;
nothing starts claude-session. Clock origins are fixed local wall-clock times (2036) away from
midnight.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue.rerank import execute, results
from ticket_queue.rerank.bundled import BundledResult
from ticket_queue.rerank.runner import CommandFailure
from ticket_queue.rerank.triggers import Plan, skip_reason
from ticket_queue.store import Store

from .cmdhelpers import run, run_json
from .fakes import FakeBins
from .helpers import validate_against
from .manualhelpers import sql
from .refreshhelpers import log_records, rows
from .rerankhelpers import Clock, config, seed_three
from .test_cmd_rerank import _fake_refresh, _refresh, rerank_run


def local(hour: int, minute: int = 0, day: int = 15) -> datetime:
    return datetime(2036, 6, day, hour, minute).astimezone(UTC)


NOW = local(12)


def plan(**over: object) -> Plan:
    fields: dict[str, object] = {
        "manual": False,
        "named": False,
        "global_enabled": True,
        "board_enabled": True,
        "candidates": 3,
        "input_hash": "a" * 64,
        "last_valid_hash": None,
        "state": results.State(),
        "started_today": 0,
        "min_interval": timedelta(hours=1),
        "daily_limit": 8,
        "now": NOW,
    }
    fields.update(over)
    return Plan(**fields)  # type: ignore[arg-type]


# -- the pure decision --------------------------------------------------------------------------


def test_no_cap_never_blocks_whatever_was_spent_or_unknown() -> None:
    assert skip_reason(plan(cost_spent_micro=10**12, cost_unknown=5)) is None


def test_under_the_cap_runs_and_at_or_over_it_is_blocked() -> None:
    assert skip_reason(plan(max_cost_micro=300_000, cost_spent_micro=299_999)) is None
    assert skip_reason(plan(max_cost_micro=300_000, cost_spent_micro=300_000)) == "max_cost"
    assert skip_reason(plan(max_cost_micro=300_000, cost_spent_micro=900_000)) == "max_cost"


def test_a_run_with_unknown_cost_blocks_when_a_cap_is_set() -> None:
    assert skip_reason(plan(max_cost_micro=10**9, cost_unknown=1)) == "max_cost_unknown"


def test_an_exhausted_cap_is_reported_before_the_unknown_cost() -> None:
    p = plan(max_cost_micro=1, cost_spent_micro=1, cost_unknown=2)
    assert skip_reason(p) == "max_cost"


def test_the_cap_is_checked_after_the_other_reasons() -> None:
    capped: dict[str, object] = {"max_cost_micro": 1, "cost_spent_micro": 1}
    assert skip_reason(plan(started_today=8, **capped)) == "daily_limit"
    assert skip_reason(plan(last_valid_hash="a" * 64, **capped)) == "unchanged"
    assert skip_reason(plan(candidates=0, **capped)) == "no_candidates"


def test_a_manual_run_is_never_blocked_by_the_cap() -> None:
    p = plan(manual=True, max_cost_micro=1, cost_spent_micro=5, cost_unknown=3)
    assert skip_reason(p) is None


# -- the arithmetic -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usd", "micro"),
    [
        (0.0, 0),
        (0.1, 100_000),
        (0.2, 200_000),
        (0.0123, 12_300),
        (1e-7, 1),
        (2.5e-6, 3),
        (7, 7_000_000),
    ],
)
def test_a_cost_is_rounded_up_to_whole_micro_dollars(usd: float, micro: int) -> None:
    assert results.cost_micro(usd) == micro


def test_floating_point_sums_do_not_drift() -> None:
    assert 0.1 + 0.2 != 0.3  # the float sum would drift; micro-dollars do not
    assert results.cost_micro(0.1) + results.cost_micro(0.2) == results.cap_micro(0.3)


@pytest.mark.parametrize(
    ("cap", "micro"),
    [
        (None, None),
        (0.3, 300_000),
        (1e-6, 1),
        (10000.0, 10**10),
        (2.5e-6, 2),  # rounded down, unlike a cost
        (1.9e-6, 1),
    ],
)
def test_the_cap_in_micro_dollars(cap: float | None, micro: int | None) -> None:
    assert results.cap_micro(cap) == micro


# -- the stored day total -----------------------------------------------------------------------


def cost_row() -> dict[str, Any]:
    (row,) = rows("SELECT value FROM meta WHERE key = 'rerank_cost'")
    return json.loads(row[0])


def test_costs_add_up_per_start_day_and_a_new_day_starts_from_zero() -> None:
    tomorrow = NOW + timedelta(days=1)
    with Store.open(now=NOW) as store:
        for at, usd in ((NOW, 0.1), (NOW, 0.2), (tomorrow, 0.05)):
            with store.write() as tx:
                results.count_start(tx, at)
                results.record_cost(tx, at, usd)
            with store.read() as conn:
                pass
        with store.read() as conn:
            assert results.cost_state(conn, tomorrow) == (50_000, 0)
            assert results.cost_state(conn, NOW + timedelta(days=5)) == (0, 0)


def test_a_cost_of_an_earlier_day_never_overwrites_a_later_days_total() -> None:
    tomorrow = NOW + timedelta(days=1)
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)  # a run that starts today and finishes after midnight
            results.count_start(tx, tomorrow)
            results.record_cost(tx, tomorrow, 0.5)
            results.record_cost(tx, NOW, 9.0)  # late: belongs to a day that no longer counts
        with store.read() as conn:
            assert results.cost_state(conn, tomorrow) == (500_000, 0)


@pytest.mark.parametrize("stored", ["9999", "x", "2036-06-20", "9999-12-31", "2036-13-45", ""])
def test_a_damaged_or_far_future_stored_day_is_overwritten_by_the_next_cost(stored: str) -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            tx.set_meta("rerank_cost", json.dumps({"day": stored, "costed": 4, "micro": 900}))
            results.count_start(tx, NOW)
            results.record_cost(tx, NOW, 0.2)
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (200_000, 0)


@pytest.mark.parametrize(
    ("ahead", "total"),
    [(2, (0, 1)), (3, (200_000, 0))],
    ids=["horizon-is-a-real-later-day-and-drops", "past-horizon-is-damage-and-is-overwritten"],
)
def test_the_stored_day_horizon_is_two_days(ahead: int, total: tuple[int, int]) -> None:
    stored = results.local_day(NOW + timedelta(days=ahead))
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            tx.set_meta("rerank_cost", json.dumps({"day": stored, "costed": 4, "micro": 900}))
            results.count_start(tx, NOW)
            results.record_cost(tx, NOW, 0.2)
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == total


def test_a_cost_for_yesterday_is_still_dropped_when_today_is_stored() -> None:
    yesterday = NOW - timedelta(days=1)
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)
            results.record_cost(tx, NOW, 0.5)
            results.record_cost(tx, yesterday, 9.0)
            results.record_cost(tx, NOW - timedelta(days=2), 9.0)
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (500_000, 0)


def test_more_costed_runs_than_started_today_reads_as_damaged() -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)
            tx.set_meta(
                "rerank_cost",
                json.dumps({"day": results.local_day(NOW), "costed": 2, "micro": 5}),
            )
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (0, 1)


@pytest.mark.parametrize("usd", [-0.5, float("nan"), float("inf"), float("-inf")])
def test_a_negative_or_non_finite_cost_is_ignored_and_the_run_stays_unknown(usd: float) -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)
            results.count_start(tx, NOW)
            results.record_cost(tx, NOW, 0.3)
            results.record_cost(tx, NOW, usd)
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (300_000, 1)


def test_a_started_run_without_a_recorded_cost_is_unknown_and_an_in_flight_one_too() -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)
            results.count_start(tx, NOW)
            results.record_cost(tx, NOW, 0.1)
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (100_000, 1)


def test_a_damaged_total_reads_as_zero_known_cost_so_started_runs_are_unknown() -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.count_start(tx, NOW)
            tx.set_meta("rerank_cost", "{not json")
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (0, 1)
        with store.write() as tx:
            tx.set_meta(
                "rerank_cost",
                json.dumps({"day": results.local_day(NOW), "costed": -1, "micro": "x"}),
            )
        with store.read() as conn:
            assert results.cost_state(conn, NOW) == (0, 1)


def test_the_start_under_the_lock_refuses_at_the_cap_and_for_unknown_cost() -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            assert results.try_start_reason(tx, NOW, 8, 300_000) is None
        with store.write() as tx:  # the first run is in flight: its cost is not known yet
            assert results.try_start_reason(tx, NOW, 8, 300_000) == "max_cost_unknown"
        with store.write() as tx:
            results.record_cost(tx, NOW, 0.3)
        with store.write() as tx:
            assert results.try_start_reason(tx, NOW, 8, 300_000) == "max_cost"
        with store.write() as tx:  # a manual start (no limit, no cap) is never refused
            assert results.try_start_reason(tx, NOW, None, None) is None
        with store.read() as conn:
            assert results.started_today(conn, NOW) == 2  # the refused starts counted nothing


def test_with_no_cap_the_start_ignores_the_costs() -> None:
    with Store.open(now=NOW) as store:
        for _ in range(3):
            with store.write() as tx:
                assert results.try_start_reason(tx, NOW, 8, None) is None


# -- through the commands -----------------------------------------------------------------------


class Rig:
    def __init__(
        self, go: Callable[[], tuple[str, str | None]], clock: Clock, slot: list[Any]
    ) -> None:
        self.go = go
        self.clock = clock
        self.calls = slot


def make_rig(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
    costs: list[float | None],
    start: datetime | None = None,
    **rerank: Any,
) -> tuple[Rig, Path]:
    cfg = config(tmp_path, auto=True, min_interval="1m", daily_limit=100, **rerank)
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, start or local(6))
    queue: Iterator[float | None] = iter(costs)
    calls: list[Any] = []
    inner = execute._run_slot

    def slot(*args: Any, **kw: Any) -> Any:
        res = inner(*args, **kw)
        calls.append(res.run_id)
        return BundledResult(
            res.output, res.stderr, res.dropped, res.run_id, res.duration_ms,
            cost_usd=next(queue),
        )  # fmt: skip

    monkeypatch.setattr(execute, "_run_slot", slot)
    goals = iter("abcdefghijklmnop")

    def go() -> tuple[str, str | None]:
        text = cfg.read_text()
        cfg.write_text(re.sub(r"goals: .*", f"goals: g{next(goals)}", text))
        clock.advance(minutes=2)
        _, body = _refresh(capsys, cfg, "--board", "zeta")
        r = body["rerank"][0]
        return r["outcome"], r["reason"]

    return Rig(go, clock, calls), cfg


def test_with_no_cap_the_behaviour_is_unchanged_whatever_the_costs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [None, 99.0, None, 5.0])
    assert [r.go() for _ in range(4)] == [("ok", None)] * 4
    assert log_of("rerank_skipped") == []


def log_of(event: str) -> list[dict[str, Any]]:
    return [x for x in log_records() if x["event"] == event]


def test_runs_under_the_cap_go_on_and_the_run_that_reaches_it_is_the_last(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.1, 0.1, 0.1, 0.1], max_cost=0.3)
    assert [r.go() for _ in range(4)] == [("ok", None)] * 3 + [("skipped", "max_cost")]
    assert len(r.calls) == 3  # the blocked run never started
    assert rows("SELECT started FROM rerank_runs") == [(3,)]
    assert [x["reason"] for x in log_of("rerank_skipped")] == ["max_cost"]
    assert cost_row()["micro"] == 300_000


def test_spent_equal_to_the_cap_blocks_even_when_the_float_sum_would_drift(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.1, 0.2, 0.0], max_cost=0.3)
    assert [r.go() for _ in range(3)] == [("ok", None), ("ok", None), ("skipped", "max_cost")]


def test_one_run_can_overshoot_the_cap_and_then_the_day_is_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.25, 0.25, 0.0], max_cost=0.3)
    assert [r.go() for _ in range(3)] == [("ok", None), ("ok", None), ("skipped", "max_cost")]
    assert cost_row()["micro"] == 500_000


def test_a_run_without_cost_blocks_the_rest_of_the_day_only_when_a_cap_is_set(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [None, 0.0], max_cost=5)
    assert [r.go() for _ in range(2)] == [("ok", None), ("skipped", "max_cost_unknown")]
    assert [x["reason"] for x in log_of("rerank_skipped")] == ["max_cost_unknown"]
    assert len(r.calls) == 1


def test_a_manual_run_is_exempt_but_its_cost_counts_for_later_automatic_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.3, 0.4, 0.0], max_cost=0.3)
    assert r.go() == ("ok", None)
    assert r.go() == ("skipped", "max_cost")
    code, body = rerank_run(capsys, cfg)  # manual: runs although the cap is reached
    assert code == 0 and body["results"][0]["outcome"] == "ok"
    assert cost_row()["micro"] == 700_000
    assert rows("SELECT started FROM rerank_runs") == [(2,)]


def test_a_manual_run_without_cost_blocks_later_automatic_runs_of_the_day(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, [None, 0.0], max_cost=5)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    assert rows("SELECT started FROM rerank_runs") == [(1,)]
    assert r.go() == ("skipped", "max_cost_unknown")


def test_the_cap_resets_at_the_local_midnight_for_known_and_unknown_costs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(
        tmp_path, capsys, fakebin, monkeypatch, [0.3, None, 0.1, 0.0], local(22, 0), max_cost=0.3
    )
    assert r.go() == ("ok", None)  # 22:02
    assert r.go() == ("skipped", "max_cost")  # 22:04
    r.clock.advance(hours=3)  # 01:04 the next local day
    assert r.go() == ("ok", None)  # a fresh day: the unknown-cost run is the only one
    assert r.go() == ("skipped", "max_cost_unknown")
    assert rows("SELECT started FROM rerank_runs ORDER BY day") == [(1,), (1,)]


def test_a_cap_set_after_the_day_began_counts_the_runs_already_started(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.2, 0.0])
    assert r.go() == ("ok", None)
    cfg.write_text(cfg.read_text().replace('"enabled"', '"max_cost": 0.2, "enabled"'))
    assert r.go() == ("skipped", "max_cost")


def test_a_cap_reached_between_the_check_and_the_start_skips_the_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.0], max_cost=0.3)
    # another board's run finishes just after this run's check read an empty day
    real = results.cost_state
    reads: list[int] = []

    def stale(conn: Any, now: datetime) -> tuple[int, int]:
        reads.append(1)
        return (0, 0) if len(reads) == 1 else real(conn, now)  # only the first read is stale

    monkeypatch.setattr(results, "cost_state", stale)
    day = results.local_day(local(6) + timedelta(minutes=2))
    with Store.open():
        pass
    sql("INSERT INTO rerank_runs(day, started) VALUES (?, 1)", day)
    sql("INSERT INTO meta(key, value) VALUES ('rerank_cost', ?)",
        json.dumps({"day": day, "costed": 1, "micro": 300_000}))  # fmt: skip
    assert r.go() == ("skipped", "max_cost")
    assert r.calls == []
    assert rows("SELECT started FROM rerank_runs") == [(1,)]
    assert [x["reason"] for x in log_of("rerank_skipped")] == ["max_cost"]
    assert log_of("rerank") == []


def test_the_skip_is_in_the_refresh_and_rerank_outputs_and_matches_the_schemas(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.5], max_cost=0.3)
    assert r.go() == ("ok", None)
    goals = re.sub(r"goals: .*", "goals: other", cfg.read_text())
    cfg.write_text(goals)
    r.clock.advance(minutes=5)
    code, body = _refresh(capsys, cfg, "--board", "zeta")
    validate_against("cli/refresh.json", body)
    assert body["rerank"][0]["reason"] == "max_cost"
    for rec in log_of("rerank_skipped"):
        validate_against("log.json", rec)


def test_a_failed_run_blocks_the_next_automatic_run_of_the_day_not_the_backoff(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.1], local(6), max_cost=5)
    good = execute._run_slot

    def boom(*args: Any, **kw: Any) -> Any:
        raise CommandFailure("timeout", "the command did not finish")

    monkeypatch.setattr(execute, "_run_slot", boom)
    assert r.go() == ("failed", "timeout")
    monkeypatch.setattr(execute, "_run_slot", good)
    r.clock.advance(hours=3)  # far past min_interval and the backoff
    assert r.go() == ("skipped", "max_cost_unknown")
    assert r.calls == []


def test_an_in_flight_run_of_one_board_blocks_the_start_of_another(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.1], max_cost=5)
    inner = execute._run_slot
    seen: list[str | None] = []

    def slot(*args: Any, **kw: Any) -> Any:
        with Store.open() as other, other.write() as tx:  # board B starts while A is running
            seen.append(results.try_start_reason(tx, r.clock.at, 100, results.cap_micro(5)))
        return inner(*args, **kw)

    monkeypatch.setattr(execute, "_run_slot", slot)
    assert r.go() == ("ok", None)
    assert seen == ["max_cost_unknown"]


def test_a_run_that_finishes_after_midnight_counts_to_its_start_day(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, _ = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.3], local(23, 57), max_cost=0.3)
    inner = execute._run_slot

    def slot(*args: Any, **kw: Any) -> Any:
        res = inner(*args, **kw)
        r.clock.advance(minutes=5)  # now past local midnight
        return res

    monkeypatch.setattr(execute, "_run_slot", slot)
    assert r.go() == ("ok", None)  # started 23:59
    start_day = local(23, 59)
    with Store.open() as store, store.read() as conn:
        assert results.cost_state(conn, start_day) == (300_000, 0)
        assert results.cost_state(conn, start_day + timedelta(days=1)) == (0, 0)


def test_the_skip_says_why_and_when_it_unblocks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, [0.5, None, 0.0], max_cost=0.3)
    assert r.go() == ("ok", None)
    cfg.write_text(re.sub(r"goals: .*", "goals: other", cfg.read_text()))
    r.clock.advance(minutes=5)
    code, out, err = run(capsys, cfg, "refresh", "--board", "zeta")
    assert "resumes at the next local day" in out + err
    r.clock.advance(minutes=5)
    code, out, err = run(capsys, cfg, "refresh", "--board", "zeta", "--json")
    assert json.loads(out)["rerank"][0]["reason"] == "max_cost"
    assert "resumes at the next local day" in err  # notes go to stderr, not into the document


def test_the_unknown_cost_skip_names_the_causes_and_the_manual_override(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, [None, 0.0], max_cost=5)
    assert r.go() == ("ok", None)
    cfg.write_text(re.sub(r"goals: .*", "goals: other", cfg.read_text()))
    r.clock.advance(minutes=5)
    code, out, err = run(capsys, cfg, "refresh", "--board", "zeta", "--json")
    assert json.loads(out)["rerank"][0]["reason"] == "max_cost_unknown"
    (note,) = [n for n in err.splitlines() if "paused until the next local day" in n]
    assert "Raising rerank.max_cost does not lift it; removing the cap does" in note
    assert "A manual `rerank` runs regardless but does not clear the block" in note


def test_the_reasons_are_in_the_schema_enum_and_the_log_enum() -> None:
    from .helpers import ROOT

    defs = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))
    enum = defs["$defs"]["rerank_skip_reason"]["enum"]
    assert "max_cost" in enum and "max_cost_unknown" in enum


def test_a_probe_is_neither_blocked_nor_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config(tmp_path, max_cost=0.3)
    seed_three()
    day = results.local_day(datetime.now(UTC))
    with Store.open():
        pass
    sql("INSERT INTO rerank_runs(day, started) VALUES (?, 3)", day)
    sql("INSERT INTO meta(key, value) VALUES ('rerank_cost', ?)",
        json.dumps({"day": day, "costed": 3, "micro": 5_000_000}))  # fmt: skip
    code, body = run_json(capsys, cfg, "validate", "--probe")
    assert body["probe"]["probe_ok"] is True
    assert rows("SELECT started FROM rerank_runs") == [(3,)]
    assert cost_row() == {"day": day, "costed": 3, "micro": 5_000_000}
