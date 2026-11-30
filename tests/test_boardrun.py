"""A board's whole refresh through the fake ticketctl: re-reads, failures, holds (issue #19)."""
# ruff: noqa: E501

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import boardrun, leases, refresh
from ticket_queue.config_model import ConfigModel
from ticket_queue.exitcodes import TqError
from ticket_queue.logs import LogFile
from ticket_queue.store import Store, format_ts

from .fakes import FakeBins, ticket
from .test_failures import canned, err

T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)

CFG = ConfigModel.model_validate(
    {
        "boards": {
            "main": {"source": {"projects": ["APP"]}, "rules": {"sprint": False}},
            "off": {"enabled": False, "source": {"projects": ["OFF"]}},
        }
    }
)


class Runner:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        with Store.open(directory, now=T0) as s:
            self.lease = leases.try_acquire(s, "refresh", "main", heartbeat=False)
        assert self.lease is not None
        self.clock = T0

    def at(self, moment: datetime) -> Runner:
        self.clock = moment
        return self

    def run(self, **kw: Any) -> boardrun.BoardRun:
        kw.setdefault("unowned_claims", True)
        return boardrun.run_board(
            board="main",
            site="main",
            cfg=CFG,
            open_store=lambda: Store.open(self.directory, now=self.clock),
            log=LogFile(self.directory, 10 * 1024 * 1024, 3),
            lease=self.lease,
            now=lambda: self.clock,
            **kw,
        )

    def row(self) -> dict[str, Any]:
        with Store.open(self.directory, now=self.clock) as s, s.read() as conn:
            found = refresh.stored_state(conn, "main")
        assert found is not None
        return found

    def gone(self, key: str) -> str | None:
        with Store.open(self.directory, now=self.clock) as s, s.read() as conn:
            return conn.execute("SELECT gone_at FROM tickets WHERE key = ?", (key,)).fetchone()[0]  # type: ignore[no-any-return]


@pytest.fixture
def rn(tmp_path: Path) -> Runner:
    return Runner(tmp_path / "state")


def two(fakebin: FakeBins, **over: Any) -> None:
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], **over)


def calls(fakebin: FakeBins, verb: str) -> int:
    return sum(1 for a in fakebin.argvs("ticketctl") if verb in a)


def test_a_departure_between_two_refreshes_is_caught_by_the_reread(
    fakebin: FakeBins, rn: Runner
) -> None:
    two(fakebin)
    first = rn.run()
    assert first.commit is not None and first.commit.status == "ok"
    assert rn.gone("APP-2") is None
    # APP-2 is deleted: the incremental search returns nothing for it, only a re-read can tell
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1")])
    second = rn.at(T0 + timedelta(minutes=10)).run()
    assert second.commit is not None and second.commit.mode == "incremental"
    assert (
        second.commit.counts.departures_checked == 2
        and second.commit.counts.departures_unchecked == 0
    )
    assert rn.gone("APP-2") is not None and rn.gone("APP-1") is None


def test_a_forbidden_key_stays_and_counts_unchecked(fakebin: FakeBins, rn: Runner) -> None:
    two(fakebin)
    rn.run()
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-1")],
        key_errors={"APP-2": {"exit": 12, "code": "forbidden", "reason": None}},
    )
    res = rn.at(T0 + timedelta(minutes=10)).run()
    assert res.commit is not None and res.commit.counts.departures_unchecked == 1
    assert rn.gone("APP-2") is None and rn.row()["status"] == "ok"


def test_a_failed_reread_never_skips_the_commit(fakebin: FakeBins, rn: Runner) -> None:
    two(fakebin)
    rn.run()
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-1", title="changed", updated="2026-11-29T12:05:00Z")],
        responses=[{"match": ["get"], "exit": 12, "stdout": err("unavailable")}],
    )
    res = rn.at(T0 + timedelta(minutes=10)).run()
    assert res.commit is not None and res.commit.committed
    assert (res.commit.counts.departures_checked, res.commit.counts.departures_unchecked) == (0, 2)
    assert res.commit.counts.upserted == 1
    assert rn.row()["status"] == "ok"
    assert rn.row()["last_refresh_at"] == format_ts(T0 + timedelta(minutes=10))


def test_a_rate_limited_board_is_not_called_until_retry_after(
    fakebin: FakeBins, rn: Runner
) -> None:
    two(fakebin, responses=[canned(12, err("rate_limited", retry=90), times=1)])
    first = rn.run()
    assert first.failure is not None and first.failure.status == "refresh_failed"
    assert rn.row()["status"] == "refresh_failed"
    made = len(fakebin.invocations("ticketctl"))
    held = rn.at(T0 + timedelta(seconds=30)).run()
    assert held.held_for == 60 and held.fetched is None and held.commit is None
    assert len(fakebin.invocations("ticketctl")) == made  # no call at all
    still = rn.at(T0 + timedelta(seconds=89)).run()
    assert still.held_for == 1 and len(fakebin.invocations("ticketctl")) == made
    ok = rn.at(T0 + timedelta(seconds=90)).run()
    assert ok.held_for is None and ok.commit is not None and rn.row()["status"] == "ok"
    assert rn.row()["retry_after"] is None


def test_a_held_board_stays_refresh_failed_and_nothing_is_written(
    fakebin: FakeBins, rn: Runner
) -> None:
    two(fakebin, responses=[canned(12, err("rate_limited", retry=90), times=1)])
    rn.run()
    before = rn.row()
    rn.at(T0 + timedelta(seconds=30)).run()
    assert rn.row() == before


def test_a_disabled_board_is_retried_every_refresh_and_recovers(
    fakebin: FakeBins, rn: Runner
) -> None:
    two(fakebin, responses=[canned(22, err("ambiguous_site"), times=2)])
    for minute in (0, 1):
        res = rn.at(T0 + timedelta(minutes=minute)).run()
        assert res.failure is not None and res.failure.status == "disabled"
        assert rn.row()["status"] == "disabled"
    assert rn.row()["status_since"] == format_ts(T0)
    ok = rn.at(T0 + timedelta(minutes=2)).run()  # the third call is answered normally
    assert ok.commit is not None and ok.commit.previous_status == "disabled"
    stored = rn.row()
    assert (stored["status"], stored["error_json"]) == ("ok", None)


def test_a_failed_fetch_commits_nothing_and_a_dry_run_not_even_the_status(
    fakebin: FakeBins, rn: Runner
) -> None:
    two(fakebin, responses=[canned(12, err("forbidden"))])
    res = rn.run(dry_run=True)
    assert res.failure is not None and res.transition is None
    with Store.open(rn.directory, now=T0) as s, s.read() as conn:
        assert board_row_of(conn) is None


def log_lines(rn: Runner) -> list[dict[str, Any]]:
    path = rn.directory / "log.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_a_failed_fetch_appends_a_refresh_log_record(fakebin: FakeBins, rn: Runner) -> None:
    two(fakebin, responses=[canned(12, err("forbidden"))])
    rn.run()
    (rec,) = log_lines(rn)
    assert rec["event"] == "refresh" and rec["board"] == "main"
    assert (rec["status"], rec["mode"], rec["error_code"]) == (
        "refresh_failed",
        "full",
        "lower_failed",
    )
    assert rec["counts"] == {
        "fetched": 0, "upserted": 0, "members_removed": 0,
        "departures_checked": 0, "departures_unchecked": 0,
    }  # fmt: skip


def test_a_failed_dry_run_appends_no_record(fakebin: FakeBins, rn: Runner) -> None:
    two(fakebin, responses=[canned(12, err("forbidden"))])
    rn.run(dry_run=True)
    assert log_lines(rn) == []


def test_a_failure_with_a_lost_lease_writes_nothing(fakebin: FakeBins, rn: Runner) -> None:
    two(fakebin, responses=[canned(12, err("forbidden"))])
    assert rn.lease is not None
    with Store.open(rn.directory, now=T0) as s, s.write() as tx:
        tx.conn.execute("DELETE FROM leases WHERE object = ?", (rn.lease.object,))
    with pytest.raises(TqError) as caught:
        rn.run()
    assert caught.value.code == "unavailable"
    with Store.open(rn.directory, now=T0) as s, s.read() as conn:
        assert board_row_of(conn) is None
    assert log_lines(rn) == []


def board_row_of(conn: Any) -> Any:
    return refresh.stored_state(conn, "main")


def test_a_failure_is_stored_with_its_error_body(fakebin: FakeBins, rn: Runner) -> None:
    two(fakebin, responses=[canned(12, err("auth_required", details={"token_env": "JIRA_TOKEN"}))])
    res = rn.run()
    assert res.transition is not None and res.transition.status == "refresh_failed"
    body = json.loads(rn.row()["error_json"])
    assert body["code"] == "lower_failed" and "JIRA_TOKEN" in body["message"]


def test_an_excluded_board_cannot_be_run(rn: Runner) -> None:
    with pytest.raises(ValueError, match="not enabled"):
        boardrun.run_board(
            board="off", site="main", cfg=CFG, open_store=lambda: Store.open(rn.directory, now=T0),
            log=LogFile(rn.directory, 1024 * 1024, 3), lease=None, now=lambda: T0,
        )  # fmt: skip
