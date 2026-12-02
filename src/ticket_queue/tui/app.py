"""``BrowseApp``: the Textual application of ``ticket-queue browse`` (needs Textual).

The app owns the request (board tab, query, filter, ``a``), the ``ListState`` and the last
``Snapshot``. Every read of the store runs in a worker thread (``snapshot.load``), one at a time
per group: a newer request makes an older answer stale (a generation number), and the UI thread
replaces the whole snapshot at once, so the table never mixes two reads. An error while reading
(a refused query, a locked or newer store, anything else) is shown in the status line and the
previous snapshot stays; the UI never dies of a failed read.

The timer of the automatic refresh and the workers stop on every way out (Textual stops them when
the app exits, and ``on_unmount`` stops the timer first).

TODO(#40): the detail pane, ``r`` / ``R`` and the ``[refreshing]`` marker; the interval timer here
re-reads the store only (it never runs a refresh).
TODO(#41): the actions, ``o`` and ``S`` and the result file (``--result-file`` is accepted by the
command and not used here).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Callable
from pathlib import Path

from textual.app import App
from textual.binding import Binding
from textual.timer import Timer

from .. import cli, render
from ..cli import Context
from ..exitcodes import TqError
from . import bindings, dropin, history, snapshot, view
from .screens import FilterScreen, HelpScreen, ListScreen, PanelResult, QueryPanel
from .snapshot import Request, Snapshot
from .state import ListState


def _safe(text: str) -> str:
    return render.sanitize_line(text, max_chars=300)


class BrowseApp(App[int]):
    """The list, the query panel and their keys."""

    BINDINGS = [Binding(k, a, show=False) for k, a in bindings.keys_for(bindings.ANY)]

    def __init__(
        self,
        ctx: Context,
        *,
        board: str | None = None,
        focus: str | None = None,
        interval: float | None = None,
    ) -> None:
        super().__init__(ansi_color=True)
        self.ctx = ctx
        self.boards = snapshot.board_names(ctx)
        default = ctx.cfg.browse.query or ""
        self.default_query = default
        self.request = Request(board=board, query=default)  # what the shown snapshot answers
        self._wanted = self.request  # what the user asked for last (every key updates it at once)
        self.state = ListState()
        self.snapshot: Snapshot | None = None
        self.message = ""
        self._startup_warning = ""  # shown whenever there is no other message (until Apply)
        self.interval = interval
        self.history: list[str] = []
        self._focus = focus
        self._focus_tried_all = False
        self._generation = 0
        self._timer: Timer | None = None
        self.loads = 0  # answers applied (tests wait for it)
        self.crash: Exception | None = None  # an unhandled error: ``run`` raises it after the exit
        if default:
            self._check_default(default)

    def _check_default(self, text: str) -> None:
        from ..query import parse

        try:
            parse(text)
        except TqError as exc:
            self.default_query = ""
            self.request = dataclasses.replace(self.request, query="")
            self._wanted = self.request
            self._startup_warning = _safe(f"browse.query was not applied: {exc.message}")
            self.message = self._startup_warning

    def _handle_exception(self, error: Exception) -> None:
        """An unhandled error ends the UI without Textual's report.

        Textual's own report prints a traceback with the local variables of every frame, which
        would put ticket text and configuration on the terminal unsanitized; here the error is
        kept, the terminal is restored by the normal exit, and ``run`` raises it so that
        ``cli`` prints the usual ``internal error`` line (exit 1).
        """
        if self.crash is None:
            self.crash = error
        self.exit(return_code=1)

    # -- life ---------------------------------------------------------------------------------

    def on_mount(self) -> None:
        loop = asyncio.get_running_loop()

        def wake() -> None:  # runs in the signal handler: only hand the exit to the loop
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(self.exit, 0)

        cli.notify_on_signal(wake)
        self.push_screen(ListScreen())
        dropin.clean_stale(self.ctx.cfg.dropin_dir)
        self.history = history.load()
        self.reload()
        if self.interval is not None:
            self._timer = self.set_interval(self.interval, self.reload)

    def on_unmount(self) -> None:
        cli.notify_on_signal(None)
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    @property
    def main(self) -> ListScreen | None:
        for screen in self.screen_stack:
            if isinstance(screen, ListScreen):
                return screen
        return None

    # -- reads --------------------------------------------------------------------------------

    def reload(self, request: Request | None = None) -> None:
        """Read the store for ``request`` (default: the wanted one) in a worker thread.

        A request given here becomes the wanted one at once, so a later tick or key starts from
        it and never from the older request the table still shows (``self.request`` follows the
        shown snapshot, in ``_loaded`` only).
        """
        if request is not None:
            self._wanted = request
        self._generation += 1
        generation = self._generation
        wanted = self._wanted
        self.run_worker(
            lambda: self._read(wanted, generation),
            thread=True,
            exclusive=True,
            group="snapshot",
            name="snapshot",
            exit_on_error=False,
        )

    def _read(self, request: Request, generation: int) -> None:
        """The worker: no widget is touched here, the answer goes through ``call_from_thread``."""
        snap: Snapshot | None = None
        error = ""
        try:
            snap = snapshot.load(self.ctx, request)
        except TqError as exc:
            error = _safe(exc.message)
        except Exception as exc:  # noqa: BLE001 - a failed read never ends the UI
            error = f"internal error ({type(exc).__name__})"
        try:
            self.call_from_thread(self._guarded, self._loaded, generation, request, snap, error)
        except RuntimeError:
            pass  # the app is gone

    def _guarded(self, callback: Callable[..., None], *args: object) -> None:
        """Run a worker's answer on the UI thread; an error in it is an internal error.

        A worker thread does not report the error of a callback it ran through
        ``call_from_thread`` (the app would stay on "loading..."), so it goes to the same handler
        as any other unhandled error.
        """
        try:
            callback(*args)
        except Exception as exc:  # noqa: BLE001 - routed to the one place that ends the UI
            self._handle_exception(exc)

    def _loaded(self, generation: int, request: Request, snap: Snapshot | None, error: str) -> None:
        if generation != self._generation:
            return  # a newer request is on its way
        self.loads += 1
        if snap is None:
            self.message = error
        else:
            self.request = request
            self.snapshot = snap
            self.message = self._startup_warning
            self.state.replace(snap)
            self._apply_focus(snap)
        self.redraw()

    def _apply_focus(self, snap: Snapshot) -> None:
        if self._focus is None:
            return
        site, _, key = self._focus.rpartition(":")
        if self.state.focus_ticket(site or None, key):
            self._focus = None
        elif not self._wanted.show_all and not self._focus_tried_all:
            self._focus_tried_all = True
            self.reload(dataclasses.replace(self._wanted, show_all=True))
        else:
            self.message = _safe(f"{self._focus} is not in the list")
            self._focus = None

    def clear_message(self) -> None:
        """Drop the last message; the startup warning stays until the user applies a query."""
        self.message = self._startup_warning

    def redraw(self) -> None:
        main = self.main
        if main is not None:
            main.redraw()

    # -- text of the bars ---------------------------------------------------------------------

    def tabs_text(self) -> str:
        return view.tabs_line(self.boards, self.request.board)

    def query_text(self) -> str:
        return view.query_line(self.request, self.state)

    def status_text(self) -> str:
        return view.status_line(self.snapshot, self.state, self.request.board, self.message)

    def empty_text(self) -> str:
        return "loading..." if self.snapshot is None else view.empty_text(self.snapshot)

    # -- what the keys do ---------------------------------------------------------------------

    def switch_board(self, step: int) -> None:
        tabs: list[str | None] = [None, *self.boards]
        here = tabs.index(self._wanted.board) if self._wanted.board in tabs else 0
        board = tabs[(here + step) % len(tabs)]
        self.reload(dataclasses.replace(self._wanted, board=board))

    def toggle_all(self) -> None:
        self.reload(dataclasses.replace(self._wanted, show_all=not self._wanted.show_all))

    def open_filter(self) -> None:
        def done(text: str | None) -> None:
            if text is not None:
                self.reload(dataclasses.replace(self._wanted, quick=text.strip()))

        self.push_screen(FilterScreen(self._wanted.quick), done)

    def open_panel(self) -> None:
        def done(result: PanelResult | None) -> None:
            if result is None:
                return
            self.state.clear_sort()
            self._startup_warning = ""  # the user chose a query
            remembered = history.remember(result.query, known=self.history)
            if remembered is not None:
                self.history = remembered
            self.reload(dataclasses.replace(self._wanted, query=result.query))

        panel = QueryPanel(self._wanted.query, self.default_query, self.snapshot, self.history)
        self.push_screen(panel, done)

    def action_help(self) -> None:
        if not isinstance(self.screen, HelpScreen):
            self.push_screen(HelpScreen())

    async def action_quit(self) -> None:
        self.exit(0)

    # -- the panel's helpers (the panel calls these; the work runs off the UI thread) ---------

    def preview_query(self, text: str, show: Callable[[str, int, int, int, str], None]) -> None:
        snap = self.snapshot
        request = dataclasses.replace(self.request, query=text)

        def work() -> None:
            matched = unknown = universe = 0
            error = ""
            try:
                if snap is not None:
                    found = snapshot.preview(snap, request)
                    matched, unknown, universe = found.matched, found.unknown, found.universe
                else:
                    snapshot.compile_request(request)
            except TqError as exc:
                error = _safe(exc.message)
            except Exception as exc:  # noqa: BLE001
                error = f"internal error ({type(exc).__name__})"
            try:
                self.call_from_thread(self._guarded, show, text, matched, unknown, universe, error)
            except RuntimeError:
                pass

        self.run_worker(
            work, thread=True, exclusive=True, group="preview", name="preview", exit_on_error=False
        )

    def write_default(self, text: str, show: Callable[[str], None]) -> None:
        try:
            path = dropin.write_default(self.ctx.cfg.dropin_dir, text)
        except dropin.DropinError as exc:
            message = _safe(f"default query not written: {exc}")
        else:
            message = _safe(f"default query written to {Path(path)}")
            self.default_query = text
        self.message = message
        show(message)
        self.redraw()


def run(ctx: Context, *, board: str | None, focus: str | None, interval: float | None) -> None:
    """Run the interface until the user quits. The terminal is restored on every way out."""
    app = BrowseApp(ctx, board=board, focus=focus, interval=interval)
    cli.hold_signals()  # SIGINT and SIGTERM are remembered; ``on_mount`` wakes the loop for them
    try:
        app.run()
    finally:
        cli.release_signals()  # raises the remembered signal: exit 130 or 143, terminal restored
    if app.crash is not None:
        raise app.crash
