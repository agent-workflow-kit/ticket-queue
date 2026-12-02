"""The pilot helpers themselves (issue #111): ``idle`` and ``wait_until`` wait for every worker.

A reload replaces an in-flight ``snapshot`` worker (it is cancelled), and Textual's own
``wait_for_complete`` raises ``WorkerCancelled`` for it; the helpers must treat a cancelled worker
as settled, but a worker that failed or never finishes must still fail the test.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.worker import WorkerFailed

from tests import tuipilot
from tests.readhelpers import seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import drive, idle, settle_workers
from ticket_queue.tui import snapshot
from ticket_queue.tui.app import BrowseApp
from ticket_queue.tui.snapshot import Request

GATE_S = 20.0


def hold_one_request(
    monkeypatch: pytest.MonkeyPatch, held: Request
) -> tuple[threading.Event, threading.Event]:
    """``snapshot.load`` blocks on ``held`` until released; returns (entered, release)."""
    real = snapshot.load
    entered, release = threading.Event(), threading.Event()

    def load(ctx: Any, request: Request) -> Any:
        if request == held:
            entered.set()
            if not release.wait(GATE_S):
                raise AssertionError("the gate was never opened")
        return real(ctx, request)

    monkeypatch.setattr(snapshot, "load", load)
    return entered, release


async def spin(condition: Any, what: str) -> None:
    for _ in range(2000):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {what}")


def spy_on_settle(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Wrap ``tests.tuipilot.settle_workers``; the event is set when ``idle`` calls it."""
    real = tuipilot.settle_workers
    entered = asyncio.Event()

    async def spy(app: BrowseApp, **kwargs: Any) -> None:
        entered.set()
        await real(app, **kwargs)

    monkeypatch.setattr(tuipilot, "settle_workers", spy)
    return entered


async def let_waiter_block(entered: asyncio.Event, waiting: asyncio.Future[None]) -> None:
    async def until_entered() -> None:
        while not entered.is_set():
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(until_entered(), 5)
    except TimeoutError:
        raise AssertionError("idle() never called settle_workers") from None
    for _ in range(20):
        await asyncio.sleep(0)
    assert not waiting.done()


def test_idle_tolerates_a_worker_cancelled_by_a_newer_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    older, newer = Request(board="zeta"), Request(board="mid")
    entered, release = hold_one_request(monkeypatch, older)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        app.reload(older)
        await spin(entered.is_set, "the older read")
        settled = spy_on_settle(monkeypatch)
        waiting = asyncio.ensure_future(idle(app, pilot))  # waits for the held worker
        await asyncio.wait_for(let_waiter_block(settled, waiting), 10)
        app.reload(newer)  # replaces (cancels) the held worker while idle() waits
        try:
            await asyncio.wait_for(waiting, 10)  # raised WorkerCancelled before the fix
        finally:
            release.set()
        await idle(app, pilot)
        assert app.request == newer

    drive(make_ctx(tmp_path), scenario)


def test_idle_still_fails_when_a_worker_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    entered, release = threading.Event(), threading.Event()

    def fail() -> None:
        entered.set()
        release.wait(GATE_S)
        raise ValueError("boom")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        app.run_worker(fail, thread=True, group="probe", name="probe", exit_on_error=False)
        await spin(entered.is_set, "the probe worker")
        settled = spy_on_settle(monkeypatch)
        waiting = asyncio.ensure_future(idle(app, pilot))
        await asyncio.wait_for(let_waiter_block(settled, waiting), 10)
        release.set()  # the worker fails while idle() waits for it
        with pytest.raises(WorkerFailed, match="boom"):
            await asyncio.wait_for(waiting, 10)

    drive(make_ctx(tmp_path), scenario)


def test_idle_times_out_naming_a_worker_that_never_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    stuck = Request(board="zeta")
    entered, release = hold_one_request(monkeypatch, stuck)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        app.reload(stuck)
        await spin(entered.is_set, "the stuck read")
        try:
            with pytest.raises(AssertionError, match=r"still running.*snapshot"):
                await settle_workers(app, deadline=0.3)
        finally:
            release.set()
        await idle(app, pilot)

    drive(make_ctx(tmp_path), scenario)
