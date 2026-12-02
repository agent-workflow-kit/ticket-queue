"""Which request the list shows (issue #39): a newer wish is never lost to an older read."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from tests.readhelpers import seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import DEADLINE_S, drive, idle, wait_until
from ticket_queue.cli import Context
from ticket_queue.tui import snapshot
from ticket_queue.tui.app import BrowseApp
from ticket_queue.tui.snapshot import Request, Snapshot


class Gate:
    """``snapshot.load`` where a read blocks until the test lets it go (per request)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.real = snapshot.load
        self.held: dict[Request, threading.Event] = {}
        self.started: list[Request] = []
        self.lock = threading.Lock()
        monkeypatch.setattr(snapshot, "load", self.load)

    def hold(self, request: Request) -> threading.Event:
        event = self.held[request] = threading.Event()
        return event

    def load(self, ctx: Context, request: Request) -> Snapshot:
        with self.lock:
            self.started.append(request)
            event = self.held.get(request)
        if event is not None and not event.wait(DEADLINE_S):
            raise AssertionError("the gate was never opened")
        return self.real(ctx, request)

    def release_all(self) -> None:
        for event in self.held.values():
            event.set()


async def settle(pilot: Pilot[Any], condition: Callable[[], bool], what: str) -> None:
    """Wait for ``condition`` without waiting for the gated workers (a deadline, no fixed sleep)."""
    end = time.monotonic() + DEADLINE_S
    while not condition():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await pilot.pause()
        await asyncio.sleep(0)


def seed() -> None:
    seed_ok("AB-1")
    seed_ok("AB-2", board="mid")


def test_a_tick_between_a_key_and_its_read_keeps_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed()
    gate = Gate(monkeypatch)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        wanted = Request(show_all=True)
        release = gate.hold(wanted)
        try:
            await pilot.press("a")
            await settle(pilot, lambda: wanted in gate.started, "the read of a")
            app.reload()  # the timer's tick, while the read of ``a`` is still running
            await settle(pilot, lambda: gate.started.count(wanted) == 2, "the tick's read")
            release.set()
            await wait_until(app, pilot, lambda: app.request.show_all, "the answer")
        finally:
            gate.release_all()
        assert app.request.show_all and all(r.show_all for r in gate.started[1:])

    drive(make_ctx(tmp_path), scenario)


def test_two_quick_tabs_go_two_boards_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    gate = Gate(monkeypatch)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        first, second = Request(board="zeta"), Request(board="mid")
        gate.hold(first)
        gate.hold(second)
        try:
            await pilot.press("tab")
            await settle(pilot, lambda: first in gate.started, "the first tab's read")
            await pilot.press("tab")  # the first read has not answered yet
            await settle(pilot, lambda: second in gate.started, "the second tab's read")
            gate.held[second].set()
            await wait_until(app, pilot, lambda: app.request.board == "mid", "the mid tab")
        finally:
            gate.release_all()
        await idle(app, pilot)
        assert app.request.board == "mid"

    drive(make_ctx(tmp_path), scenario)


def test_an_older_answer_arriving_last_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed()
    gate = Gate(monkeypatch)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        older, newer = Request(board="zeta"), Request(board="mid")
        slow = gate.hold(older)
        try:
            app.reload(older)
            await settle(pilot, lambda: older in gate.started, "the older read")
            app.reload(newer)
            await wait_until(app, pilot, lambda: app.request.board == "mid", "the newer answer")
            loads = app.loads
            slow.set()  # the older read answers last
            await idle(app, pilot)
            await settle(pilot, lambda: app.snapshot is not None, "a snapshot")
        finally:
            gate.release_all()
        assert app.request.board == "mid" and app.loads == loads

    drive(make_ctx(tmp_path), scenario)


def _run_to_crash(
    ctx: Context, arm: Callable[[BrowseApp], None], trigger: Callable[[BrowseApp], None]
) -> BrowseApp:
    async def main() -> BrowseApp:
        app = BrowseApp(ctx)
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(app, pilot, lambda: app.snapshot is not None, "the first snapshot")
            arm(app)
            trigger(app)
            await settle(pilot, lambda: app.crash is not None, "the crash")
        return app

    return asyncio.run(main())


def test_an_error_while_applying_an_answer_ends_the_ui_with_exit_code_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed()
    from ticket_queue.tui.state import ListState

    def boom(self: ListState, snap: Snapshot) -> None:
        raise ValueError("boom")

    app = _run_to_crash(
        make_ctx(tmp_path),
        lambda a: monkeypatch.setattr(ListState, "replace", boom),
        lambda a: a.reload(),
    )
    assert isinstance(app.crash, ValueError) and app.return_code == 1


def test_an_error_while_showing_the_preview_ends_the_ui_with_exit_code_1(
    tmp_path: Path,
) -> None:
    seed()

    def boom(*args: object) -> None:
        raise ValueError("boom")

    app = _run_to_crash(make_ctx(tmp_path), lambda a: None, lambda a: a.preview_query("mine", boom))
    assert isinstance(app.crash, ValueError) and app.return_code == 1


BAD_DEFAULT = "browse:\n  query: 'status ='\n"


def test_a_bad_default_query_warning_outlives_the_first_load_until_apply(tmp_path: Path) -> None:
    from tests.manualhelpers import CONFIG
    from tests.tuipilot import screen_text

    seed()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        assert "browse.query was not applied" in screen_text(app)
        app.reload()  # a timer tick, a later load
        await wait_until(app, pilot, lambda: app.loads >= 2, "the next load")
        assert "browse.query was not applied" in screen_text(app)
        await pilot.press("escape")  # leaving the header cursor clears the last message only
        assert "browse.query was not applied" in screen_text(app)
        await pilot.press("F")
        await pilot.pause()
        await pilot.press("enter")  # Apply the (empty, valid) query line
        await wait_until(app, pilot, lambda: app.loads >= 3, "the applied load")
        assert "browse.query was not applied" not in screen_text(app)

    drive(make_ctx(tmp_path, config=CONFIG + BAD_DEFAULT), scenario)
