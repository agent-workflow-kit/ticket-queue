"""SIGINT and SIGTERM while ``browse`` runs (issue #39): a clean exit through the event loop.

The handler of ``cli._signal_exits`` used to raise ``_Signalled`` from inside whatever the loop was
running. When that was a task step (not the idle selector wait) asyncio stored the BaseException on
the task, the app never exited and the second signal was ignored: a hang. These tests fire the
signal from inside a coroutine step of the app's own loop.
"""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import good, live
from tests.fakes import FakeBins
from tests.readhelpers import seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import drive, poll_until
from ticket_queue import cli, cmd_claim
from ticket_queue.tui import app as tui_app


async def _in_a_task(signum: signal.Signals) -> None:
    signal.raise_signal(signum)  # inside a task step: asyncio stores a BaseException on the task


@pytest.mark.parametrize("where", ["callback", "task"])
@pytest.mark.parametrize(("signum", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_inside_a_loop_step_exits_the_app_and_then_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals, code: int, where: str
) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    tasks: list[asyncio.Task[None]] = []  # keeps the task alive
    original_mount = tui_app.BrowseApp.on_mount
    original_run: Any = tui_app.BrowseApp.run

    def mount(self: tui_app.BrowseApp) -> None:
        original_mount(self)
        loop = asyncio.get_running_loop()
        if where == "callback":  # asyncio logs and drops a BaseException raised by a callback
            loop.call_soon(signal.raise_signal, signum)
        else:
            tasks.append(loop.create_task(_in_a_task(signum)))

    def run_headless(self: tui_app.BrowseApp, **kw: Any) -> Any:
        return original_run(self, headless=True, **kw)

    monkeypatch.setattr(tui_app.BrowseApp, "on_mount", mount)
    monkeypatch.setattr(tui_app.BrowseApp, "run", run_headless)
    with cli._signal_exits(), pytest.raises(cli._Signalled) as caught:
        tui_app.run(ctx, board=None, focus=None, interval=None)
    assert caught.value.exit_code == code


def test_a_failed_claim_output_keeps_the_tui_hold_and_a_later_signal_still_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fakebin: FakeBins
) -> None:
    """``claim`` drops the hold when its output fails; the TUI's own hold must survive that."""
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    ctx = make_ctx(tmp_path)

    def failing_output(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("output failed")

    monkeypatch.setattr(cmd_claim, "_output", failing_output)
    seen: dict[str, Any] = {}

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await poll_until(lambda: app.snapshot is not None, "the first snapshot")
        await pilot.press("a")
        await poll_until(lambda: bool(app.state.rows), "rows")
        await pilot.press("c")
        await poll_until(lambda: app.actions_done >= 1, "the action")
        seen["hold"] = cli._held["on"]
        seen["notify"] = cli._held["notify"] is not None
        seen["acting"] = app._acting
        signal.raise_signal(signal.SIGTERM)  # held: the notify wakes the loop and the app exits
        await poll_until(lambda: app._cancel.is_set(), "the exit")

    original: Any = tui_app.BrowseApp.run

    def headless(self: tui_app.BrowseApp, **kw: Any) -> Any:
        async def pilot_script(pilot: Any) -> None:
            await script(self, pilot)

        return original(self, headless=True, auto_pilot=pilot_script, **kw)

    monkeypatch.setattr(tui_app.BrowseApp, "run", headless)
    with cli._signal_exits(), pytest.raises(cli._Signalled) as caught:
        tui_app.run(ctx, board=None, focus=None, interval=None)
    assert caught.value.exit_code == 143
    assert seen == {"hold": True, "notify": True, "acting": False}


def test_a_sticky_hold_ignores_release_signals_until_the_final_release() -> None:
    with cli._signal_exits():
        cli.hold_signals(sticky=True)
        cli.release_signals()  # a command's failure path: the TUI's hold stays
        assert cli._held["on"] is True
        signal.raise_signal(signal.SIGINT)
        cli.release_signals()
        assert cli.signal_pending()
        with pytest.raises(cli._Signalled) as caught:
            cli.release_signals(final=True)
        assert caught.value.exit_code == 130
        assert cli._held["on"] is False


def test_a_worker_that_dies_with_a_base_exception_still_clears_the_busy_flag(
    tmp_path: Path,
) -> None:
    seed_ok("AB-1")

    class Died(BaseException):
        pass

    def work() -> tuple[Any, object]:
        raise Died

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        app._start(work)
        await poll_until(lambda: not app._acting, "the busy flag to clear")

    drive(make_ctx(tmp_path), script)
