"""Drive ``BrowseApp`` headless with Textual's pilot (issue #39).

``drive`` runs one scenario to completion; ``wait_until`` is the only way to wait: it repeats the
pilot's own message-queue flush and the worker flush until the condition holds or a deadline
passes (event driven, no sleeping for a fixed time).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from textual.pilot import Pilot
from textual.worker import WorkerCancelled, WorkerState

from ticket_queue.cli import Context
from ticket_queue.tui.app import BrowseApp

DEADLINE_S = 20.0


async def idle(app: BrowseApp, pilot: Pilot[Any]) -> None:
    """Flush the pilot's messages and wait for every running worker."""
    await pilot.pause()
    await settle_workers(app)
    await pilot.pause()


async def settle_workers(app: BrowseApp, *, deadline: float | None = None) -> None:
    """Wait until no worker is pending or running (a bounded deadline).

    Textual's ``wait_for_complete`` raises ``WorkerCancelled`` when a worker is cancelled during
    the wait, which ``BrowseApp.reload`` does on purpose (a newer read replaces the older one).
    Here a cancelled worker counts as settled, a worker that raised still fails the test with its
    ``WorkerFailed``, and a worker still running at the deadline fails with its name. ``deadline``
    (seconds) defaults to ``DEADLINE_S``, read at call time.
    """
    end = time.monotonic() + (DEADLINE_S if deadline is None else deadline)
    while True:
        active = active_workers(app)
        if not active:
            return
        left = end - time.monotonic()
        running = [w for w in active if w.state == WorkerState.RUNNING]
        if left <= 0:
            names = ", ".join(f"{w.name or w.group}({w.state.name})" for w in active)
            raise AssertionError(f"timed out: workers still running: {names}")
        if not running:  # only pending ones: they start on the next loop turns
            await asyncio.sleep(0)
            continue
        # Separate tasks: a timeout must not cancel the workers' own tasks by cancelling a wait.
        waits = [asyncio.ensure_future(w.wait()) for w in running]
        done, pending = await asyncio.wait(waits, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:  # the next pass makes fresh waits: never leave these unretrieved
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        failure: BaseException | None = None
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WorkerCancelled) and failure is None:
                failure = exc
        if failure is not None:
            raise failure


async def wait_until(
    app: BrowseApp, pilot: Pilot[Any], condition: Callable[[], bool], what: str = "the condition"
) -> None:
    end = time.monotonic() + DEADLINE_S
    while True:
        await idle(app, pilot)
        if condition():
            return
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")


def active_workers(app: BrowseApp) -> list[Any]:
    return [w for w in app.workers if w.state in (WorkerState.PENDING, WorkerState.RUNNING)]


def drive[T](
    ctx: Context,
    scenario: Callable[[BrowseApp, Pilot[Any]], Awaitable[T]],
    *,
    size: tuple[int, int] = (100, 30),
    **options: Any,
) -> T:
    async def main() -> T:
        app = BrowseApp(ctx, **options)
        async with app.run_test(size=size) as pilot:
            await wait_until(app, pilot, lambda: app.snapshot is not None, "the first snapshot")
            await idle(app, pilot)
            result = await scenario(app, pilot)
        assert app.crash is None, f"the app crashed: {app.crash!r}"
        return result

    return asyncio.run(main())


def table_lines(app: BrowseApp) -> list[str]:
    main = app.main
    assert main is not None
    table = main.table
    return ["".join(seg.text for seg in table.render_line(y)) for y in range(table.size.height)]


def screen_text(app: BrowseApp) -> str:
    """Every line of the list screen as text (tabs, table, query line, status line)."""
    main = app.main
    assert main is not None
    lines: list[str] = []
    for bar in ("tabs", "query", "status"):
        lines.append("".join(s.text for s in main.query_one(f"#{bar}").render_line(0)))
    return "\n".join([lines[0], *table_lines(app), lines[1], lines[2]])


def pane_lines(app: BrowseApp) -> list[str]:
    """The lines of the open detail pane as drawn (the status line last)."""
    from ticket_queue.tui.screens import DetailScreen

    screen = next(s for s in app.screen_stack if isinstance(s, DetailScreen))
    pane = screen.pane
    out = ["".join(seg.text for seg in pane.render_line(y)) for y in range(pane.size.height)]
    out.append("".join(seg.text for seg in screen.query_one("#dstatus").render_line(0)))
    return out


def pane_text(app: BrowseApp) -> str:
    return "\n".join(pane_lines(app))


def has_pane(app: BrowseApp) -> bool:
    from ticket_queue.tui.screens import DetailScreen

    return any(isinstance(s, DetailScreen) for s in app.screen_stack)


async def poll_until(condition: Callable[[], bool], what: str = "the condition") -> None:
    """Wait for ``condition`` on the event loop alone (bounded; no pilot, no worker flush).

    ``wait_until`` waits for every worker, which a test that holds one on purpose cannot allow,
    and the pilot's own flush times out when a screen is pushed by a worker's answer meanwhile.
    """
    end = time.monotonic() + DEADLINE_S
    while not condition():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)
