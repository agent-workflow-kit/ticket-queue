"""``r``, ``R`` and the automatic refresh in the running app (issue #40)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from tests.detailhelpers import scenario
from tests.fakes import FakeBins, ticket
from tests.manualhelpers import CONFIG
from tests.readhelpers import ACTIVE, seed_ok
from tests.refreshhelpers import CONFIG as RCONFIG
from tests.refreshhelpers import rows, seed_pool
from tests.tuihelpers import make_ctx
from tests.tuipilot import DEADLINE_S, drive, has_pane, idle, pane_text, screen_text
from ticket_queue import leases
from ticket_queue.store import Store
from ticket_queue.tui import refreshrun
from ticket_queue.tui.app import BrowseApp


class Hold:
    """``refreshrun.run`` that blocks until the test lets it go (and counts its calls)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.real = refreshrun.run
        self.event = threading.Event()
        self.entered = threading.Event()
        self.calls = 0
        monkeypatch.setattr(refreshrun, "run", self.run)

    def run(self, ctx: Any, boards: list[str], cancel: threading.Event) -> Any:
        self.calls += 1
        self.entered.set()
        if not self.event.wait(DEADLINE_S):
            raise AssertionError("never released")
        return self.real(ctx, boards, cancel)


async def until(pilot: Pilot[Any], condition: Any, what: str) -> None:
    end = time.monotonic() + DEADLINE_S
    while not condition():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await pilot.pause()
        await asyncio.sleep(0)


def test_r_stores_the_refresh_and_the_list_shows_the_new_tickets(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_pool(fakebin)
    hold = Hold(monkeypatch)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        assert app.state.rows == []
        await pilot.press("R")
        await until(pilot, hold.entered.is_set, "the refresh to start")
        assert "[refreshing]" in screen_text(app)  # the status line (the list is empty)
        hold.event.set()
        await until(pilot, lambda: app.refreshes == 1 and len(app.state.rows) == 3, "the rows")
        assert "[refreshing]" not in screen_text(app)
        assert "refreshed 2 boards" in screen_text(app)

    drive(make_ctx(tmp_path, config=RCONFIG), run, size=(110, 12))
    assert rows("SELECT count(*) FROM leases") == [(0,)]


def test_the_refreshing_marker_is_in_the_note_column_of_every_row(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_pool(fakebin)
    seed_ok("APP-1", board="main")
    hold = Hold(monkeypatch)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("R")
        await until(pilot, hold.entered.is_set, "start")
        assert any("[refreshing]" in line for line in screen_text(app).split("\n")[1:3])
        hold.event.set()
        await until(pilot, lambda: app.refreshes == 1, "the end")
        assert "[refreshing]" not in "\n".join(screen_text(app).split("\n")[1:3])

    drive(make_ctx(tmp_path, config=RCONFIG), run, size=(110, 12))


def test_a_second_press_while_one_runs_starts_nothing(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_pool(fakebin)
    hold = Hold(monkeypatch)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("R")
        await until(pilot, hold.entered.is_set, "start")
        await pilot.press("R", "R")
        await pilot.pause()
        assert "already running" in app.message and hold.calls == 1
        hold.event.set()
        await until(pilot, lambda: app.refreshes == 1, "the end")
        await pilot.press("R")  # a new one may start once it ended
        await until(pilot, lambda: app.refreshes == 2, "the second")
        assert hold.calls == 2

    drive(make_ctx(tmp_path, config=RCONFIG), run)


def test_a_board_another_process_refreshes_is_a_note_and_the_list_still_loads(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_pool(fakebin)
    seed_ok("APP-9", board="main")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        with Store.open() as s1, leases.held(s1, "refresh", "main") as l1:
            with Store.open() as s2, leases.held(s2, "refresh", "second") as l2:
                assert l1 is not None and l2 is not None
                await pilot.press("R")
                await until(pilot, lambda: app.refreshes == 1, "the refresh")
        assert app.message == "refresh already running elsewhere (main, second)"
        assert [r.key for r in app.state.rows] == ["APP-9"]  # read from the store, intact
        assert app.crash is None

    drive(make_ctx(tmp_path, config=RCONFIG), run)
    assert fakebin.argvs("ticketctl") == []  # nothing was called: both boards were held


@pytest.mark.parametrize("code", ["rate_limited", "auth_required"])
def test_a_failed_board_keeps_the_data_marks_it_stale_and_says_why(
    tmp_path: Path, fakebin: FakeBins, code: str
) -> None:
    seed_pool(fakebin)
    err = {
        "error": {
            "code": code, "message": "\x1b[31mhostile", "reason": None, "retryable": True,
            "retry_after_s": 30, "outcome_unknown": False, "site": "main", "key": None,
            "details": None,
        }
    }  # fmt: skip

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("R")
        await until(pilot, lambda: app.refreshes == 1 and len(app.state.rows) == 3, "first")
        before = [r.ref for r in app.state.rows]
        scenario(
            fakebin, ticket("APP-1"),
            responses=[{"match": ["search"], "exit": 12, "stdout": err, "unchecked": True}],
        )  # fmt: skip
        await pilot.press("R")
        await until(pilot, lambda: app.refreshes == 2 and app.loads >= 3, "the failed refresh")
        await idle(app, pilot)
        assert app.message.startswith("refresh partial: ")
        assert "\x1b" not in app.message
        assert [r.ref for r in app.state.rows] == before  # the data stayed
        assert "[stale:" in screen_text(app)
        assert app.crash is None

    drive(make_ctx(tmp_path, config=RCONFIG), run, size=(140, 12))


def test_a_refresh_that_cannot_run_keeps_the_snapshot(tmp_path: Path) -> None:
    seed_ok("AB-1", title="kept")  # no ticketctl at all on PATH: tool_missing

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("R")
        await until(pilot, lambda: app.refreshes == 1, "the refresh")
        assert app.message.startswith("refresh failed") and "kept" in screen_text(app)

    drive(make_ctx(tmp_path), run, size=(120, 10))


def test_a_refresh_finishing_while_a_list_read_runs_never_shows_the_older_read(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.tui import snapshot

    seed_pool(fakebin)
    seed_ok("APP-9", board="main")
    real = snapshot.load
    gate = threading.Event()
    entered = threading.Event()
    state = {"gated": False}

    def load(ctx: Any, request: Any, now: Any = None) -> Any:
        if state["gated"]:
            state["gated"] = False
            result = real(ctx, request)  # the old read has read the store already
            entered.set()
            if not gate.wait(DEADLINE_S):
                raise AssertionError("never released")
            return result
        return real(ctx, request)

    monkeypatch.setattr(snapshot, "load", load)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        state["gated"] = True
        app.reload()
        await until(pilot, entered.is_set, "the old read")
        await pilot.press("R")
        await until(pilot, lambda: app.refreshes == 1, "the refresh")
        await until(pilot, lambda: len(app.state.rows) == 3, "the newest read")
        gate.set()  # the old read answers last
        await idle(app, pilot)
        await pilot.pause()
        assert len(app.state.rows) == 3

    try:
        drive(make_ctx(tmp_path, config=RCONFIG), run)
    finally:
        gate.set()


def test_the_interval_timer_reads_the_store_then_refreshes_and_stops_with_the_app(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_pool(fakebin)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await until(pilot, lambda: app.refreshes >= 2, "two automatic refreshes")
        assert len(app.state.rows) == 3
        assert app._timer is not None

    drive(make_ctx(tmp_path, config=RCONFIG), run, interval=0.05)


def test_an_automatic_success_clears_the_note_of_an_earlier_failure(tmp_path: Path) -> None:
    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        app._refreshed(refreshrun.RefreshResult("refresh partial: main", failed=True), True)
        assert app.message == "refresh partial: main"
        app._refreshed(refreshrun.RefreshResult("refreshed 1 board"), True)
        assert app.message == ""
        app._refreshed(refreshrun.RefreshResult("refreshed 1 board"), False)
        assert app.message == "refreshed 1 board"

    seed_ok("AB-1")
    drive(make_ctx(tmp_path), run)


# -- r -------------------------------------------------------------------------------------


def test_r_rereads_the_highlighted_ticket_through_the_writer_and_never_opens_the_pane(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1", title="old title")
    scenario(
        fakebin,
        ticket("AB-1", title="live title", updated="2026-11-09T10:00:00Z", sprints=[ACTIVE]),
    )

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("r")
        await until(pilot, lambda: app.rereads == 1, "the re-read")
        await until(pilot, lambda: "live title" in screen_text(app), "the new title")
        assert not has_pane(app) and app.message == "main:AB-1 re-read"

    drive(make_ctx(tmp_path), run, size=(120, 10))
    calls = [a for a in fakebin.argvs("ticketctl") if "get" in a]
    assert len(calls) == 1 and calls[0][-1] == "AB-1"


def test_a_double_press_of_r_makes_one_call(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.tui import detail

    seed_ok("AB-1")
    scenario(fakebin, ticket("AB-1"))
    gate = threading.Event()
    entered = threading.Event()
    real = detail.reread
    calls: list[int] = []

    def slow(*a: Any) -> Any:
        calls.append(1)
        entered.set()
        gate.wait(DEADLINE_S)
        return real(*a)

    monkeypatch.setattr(detail, "reread", slow)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("r")
        await until(pilot, entered.is_set, "the call")
        await pilot.press("r", "r")
        assert "already running" in app.message
        gate.set()
        await until(pilot, lambda: app.rereads == 1, "the end")
        assert len(calls) == 1

    try:
        drive(make_ctx(tmp_path), run)
    finally:
        gate.set()


def test_a_failed_reread_is_a_sanitized_message_and_keeps_the_row(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1", title="stays")
    scenario(fakebin, ticket("OTHER-1"))

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("r")
        await until(pilot, lambda: app.rereads == 1, "the end")
        assert app.message.startswith("re-read of main:AB-1 failed")
        assert "stays" in screen_text(app)

    drive(make_ctx(tmp_path), run, size=(120, 10))


def test_r_inside_the_pane_rereads_that_ticket_and_the_pane_follows(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1", title="old")
    scenario(
        fakebin, ticket("AB-1", title="brand new", updated="2026-11-09T10:00:00Z", sprints=[ACTIVE])
    )

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("enter")
        await until(pilot, lambda: app.detail is not None and app.detail.data is not None, "data")
        await pilot.press("r")
        await until(pilot, lambda: app.rereads == 1, "the re-read")
        await until(pilot, lambda: "brand new" in pane_text(app), "the pane's new text")
        assert has_pane(app)

    drive(make_ctx(tmp_path), run, size=(100, 40))


def test_a_reread_that_makes_the_ticket_hidden_removes_it_without_naming_why(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1", title="visible")
    seed_ok("AB-2", title="neighbour")
    scenario(fakebin, ticket("AB-1", labels=["secret"], sprints=[ACTIVE]), ticket("AB-2"))
    config = CONFIG + "hidden:\n  labels: [secret]\n"

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        assert [r.key for r in app.state.rows] == ["AB-1", "AB-2"]
        await pilot.press("r")
        await until(pilot, lambda: app.rereads == 1, "the end")
        await until(pilot, lambda: [r.key for r in app.state.rows] == ["AB-2"], "the row to go")
        assert app.message == "main:AB-1 re-read" and "secret" not in screen_text(app)

    drive(make_ctx(tmp_path, config=config), run)
