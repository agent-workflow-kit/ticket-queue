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

from tests.readhelpers import seed_ok
from tests.tuihelpers import make_ctx
from ticket_queue import cli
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
