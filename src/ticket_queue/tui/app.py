"""``BrowseApp``: the Textual application of ``ticket-queue browse`` (needs Textual).

The app owns the request (board tab, query, filter, ``a``), the ``ListState`` and the last
``Snapshot``. Every read of the store runs in a worker thread (``snapshot.load``), one at a time
per group: a newer request makes an older answer stale (a generation number), and the UI thread
replaces the whole snapshot at once, so the table never mixes two reads. An error while reading
(a refused query, a locked or newer store, anything else) is shown in the status line and the
previous snapshot stays; the UI never dies of a failed read.

The timer of the automatic refresh and the workers stop on every way out (Textual stops them when
the app exits, and ``on_unmount`` stops the timer first).

The detail pane (``enter``) is a ``DetailState`` the app owns: the stored row shows at once, the
data comes from a worker (``detail.load``, one read transaction, the same builders as ``show`` and
``why``) and a generation number drops an answer a newer request has replaced; comments are read by
another worker only while their section is open and cached by ``(site, key, updated)``. ``r``
re-reads one ticket live and ``R`` (and the interval timer, after it reads the store) runs the real
refresh in a worker; each worker binds the app's cancel event to the gateway, so a quit stops it
between two ticketctl calls and the refresh lease is released by its own ``finally``. Answers of
the new workers reach the UI thread through ``call_soon_threadsafe`` (never a blocking call), so a
worker that finishes after the loop stopped cannot hang the exit.
TODO(#41): the actions, ``o`` and ``S`` and the result file (``--result-file`` is accepted by the
command and not used here).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import threading
from collections.abc import Callable
from pathlib import Path

from textual.app import App
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.timer import Timer

from .. import cli, gateway, render
from ..cli import Context
from ..exitcodes import TqError
from . import bindings, detail, dropin, history, refreshrun, snapshot, view
from .detailstate import DetailState
from .screens import DetailScreen, FilterScreen, HelpScreen, ListScreen, PanelResult, QueryPanel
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
        self.detail: DetailState | None = None  # the open detail pane
        self.comment_cache = detail.CommentCache()
        self._detail_gen = 0
        self._comment_gen = 0
        self._comment_epoch = 0  # a refresh bumps it: older comment answers are not cached
        self._refreshing = False
        self._rereading = False
        self._notice = ""  # the last refresh or re-read message (shown until a key clears it)
        self._notice_from_refresh = False
        self._pop_detail_when_free = False
        self._cancel = threading.Event()  # set on every way out: stops the workers' ticketctl calls
        self._loop: asyncio.AbstractEventLoop | None = None
        self.refreshes = 0  # finished refreshes, re-reads and detail answers (tests wait for them)
        self.rereads = 0
        self.detail_loads = 0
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

    def exit(self, result: int | None = None, return_code: int = 0, message: object = None) -> None:
        """Every way out stops the workers' ticketctl calls first (``on_unmount`` is too late)."""
        self._cancel.set()
        super().exit(result, return_code, message)  # type: ignore[arg-type]

    # -- life ---------------------------------------------------------------------------------

    def on_mount(self) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop

        def wake() -> None:  # runs in the signal handler: only hand the exit to the loop
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(self.exit, 0)

        cli.notify_on_signal(wake)
        self.push_screen(ListScreen())
        dropin.clean_stale(self.ctx.cfg.dropin_dir)
        self.history = history.load()
        self.reload()
        if self.interval is not None:
            self._timer = self.set_interval(self.interval, self.tick)

    def on_unmount(self) -> None:
        self._cancel.set()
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
            self.message = self._notice or self._startup_warning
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
        self._notice = ""
        self.message = self._startup_warning

    def _set_notice(self, text: str, *, refresh: bool = False) -> None:
        self._notice = _safe(text)
        self._notice_from_refresh = refresh
        self.message = self._notice or self._startup_warning

    def redraw(self) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, ListScreen | DetailScreen):
                # A tick or a worker answer can land while the screen's widgets are already torn
                # down (the app is quitting): there is nothing left to draw on then.
                with contextlib.suppress(NoMatches):
                    screen.redraw()

    # -- text of the bars ---------------------------------------------------------------------

    def tabs_text(self) -> str:
        return view.tabs_line(self.boards, self.request.board)

    def query_text(self) -> str:
        return view.query_line(self.request, self.state)

    def status_text(self) -> str:
        return view.status_line(
            self.snapshot, self.state, self.request.board, self.message, refreshing=self._refreshing
        )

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
            self.push_screen(HelpScreen(), lambda _: self._after_modal())

    def _after_modal(self) -> None:
        if self._pop_detail_when_free and isinstance(self.screen, DetailScreen):
            self._pop_detail_when_free = False
            self.pop_screen()

    async def action_quit(self) -> None:
        self.exit(0)

    # -- workers' answers ---------------------------------------------------------------------

    def _deliver(self, callback: Callable[..., None], *args: object) -> None:
        """Hand a worker's answer to the UI thread without blocking (the loop may be gone)."""
        loop = self._loop
        if loop is None:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._guarded, callback, *args)

    def _run_thread(self, work: Callable[[], None], group: str, *, exclusive: bool) -> None:
        def bound() -> None:
            gateway.bind_cancel(self._cancel)
            try:
                work()
            except gateway.Cancelled:
                pass  # a quit: nothing to show, the lease was released on the way out
            finally:
                gateway.bind_cancel(None)

        self.run_worker(
            bound, thread=True, exclusive=exclusive, group=group, name=group, exit_on_error=False
        )

    # -- refresh (R, the timer) ---------------------------------------------------------------

    def tick(self) -> None:
        """The interval timer: read the store first, then refresh (the same lease as cron)."""
        self.reload()
        self.start_refresh(automatic=True)

    def start_refresh(self, *, automatic: bool = False) -> None:
        if self._refreshing:
            if not automatic:
                self._set_notice("a refresh is already running", refresh=True)
                self.redraw()
            return
        if not self.boards:
            if not automatic:
                self._set_notice("no board to refresh", refresh=True)
                self.redraw()
            return
        self._refreshing = True
        self.state.set_refreshing(True)
        boards = list(self.boards)

        def work() -> None:
            result = refreshrun.run(self.ctx, boards, self._cancel)
            self._deliver(self._refreshed, result, automatic)

        self._run_thread(work, "refresh", exclusive=False)
        self.redraw()

    def _refreshed(self, result: refreshrun.RefreshResult, automatic: bool) -> None:
        self._refreshing = False
        self.state.set_refreshing(False)
        self.refreshes += 1
        if result.cancelled:
            return
        self._comment_epoch += 1
        self.comment_cache.clear()  # a refresh clears the comments cache
        if result.failed or not automatic:
            self._set_notice(result.message, refresh=True)
        elif self._notice_from_refresh:
            self._set_notice("")  # an automatic success ends the note of an earlier failure
        self.reload()
        if self.detail is not None:
            self.load_detail()  # closes the pane when the ticket became hidden
        self.redraw()

    # -- re-read of one ticket (r) ------------------------------------------------------------

    def reread(self) -> None:
        d = self.detail
        if d is not None:
            site, _, key = d.ref.partition(":")
        else:
            row = self.state.current
            if row is None:
                return
            site, key = row.site, row.key
        ref = f"{site}:{key}"
        if self._rereading:
            self._set_notice("a re-read is already running")
            self.redraw()
            return
        self._rereading = True
        self._set_notice(f"re-reading {ref}...")

        def work() -> None:
            stored: tuple[str, str] | None = None
            error = ""
            try:
                stored = detail.reread(self.ctx, site, key)
            except TqError as exc:
                error = _safe(exc.message)
            except gateway.Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - a failed re-read never ends the UI
                error = f"internal error ({type(exc).__name__})"
            self._deliver(self._reread_done, ref, stored, error)

        self._run_thread(work, "reread", exclusive=False)
        self.redraw()

    def _reread_done(self, ref: str, stored: tuple[str, str] | None, error: str) -> None:
        self._rereading = False
        self.rereads += 1
        if error:
            self._set_notice(f"re-read of {ref} failed: {error}")
        else:
            self._set_notice(f"{ref} re-read")
        site, _, key = ref.partition(":")
        self.comment_cache.drop_ticket(site, key)
        d = self.detail
        if d is not None and stored is not None and d.ref == ref:
            d.ref = f"{stored[0]}:{stored[1]}"  # a moved key: the pane follows it
        self.reload()
        if d is not None:
            self.load_detail()
        self.redraw()

    # -- the detail pane (enter) --------------------------------------------------------------

    def open_detail(self) -> None:
        row = self.state.current
        if row is None or self.detail is not None:
            return
        collapsed: set[str] = set(self.ctx.cfg.browse.detail_collapsed)
        self.detail = DetailState(row.ref, row, collapsed)
        self.push_screen(DetailScreen())
        self.load_detail()

    def close_detail(self, notice: str = "") -> None:
        self.detail = None
        self._detail_gen += 1  # answers in flight are dropped
        self._comment_gen += 1
        if notice:
            self._set_notice(notice)
        if isinstance(self.screen, DetailScreen):
            self.pop_screen()
        elif any(isinstance(s, DetailScreen) for s in self.screen_stack):
            self._pop_detail_when_free = True  # the help is on top: pop when it closes
        self.redraw()

    def load_detail(self) -> None:
        d = self.detail
        if d is None:
            return
        self._detail_gen += 1
        generation = self._detail_gen
        ref = d.ref

        def work() -> None:
            data: detail.Detail | None = None
            error = ""
            try:
                data = detail.load(self.ctx, ref, should_stop=self._cancel.is_set)
            except TqError as exc:
                error = _safe(exc.message)
            except Exception as exc:  # noqa: BLE001 - a failed read never ends the UI
                error = f"internal error ({type(exc).__name__})"
            self._deliver(self._detail_loaded, generation, ref, data, error)

        self.run_worker(
            work, thread=True, exclusive=True, group="detail", name="detail", exit_on_error=False
        )

    def _detail_loaded(
        self, generation: int, ref: str, data: detail.Detail | None, error: str
    ) -> None:
        d = self.detail
        if generation != self._detail_gen or d is None or d.ref != ref:
            return  # a newer request is on its way, or the pane closed
        self.detail_loads += 1
        if error:
            d.set_error(error)
        elif data is None:
            self.close_detail(f"{ref} is no longer listed")
            return
        else:
            if d.data is not None and d.data.updated != data.updated:
                d.set_comments()  # the shown comments belong to an older version
            d.set_data(data)
            self.ensure_comments()
        self.redraw()

    def toggle_section(self, number: int) -> None:
        d = self.detail
        if d is None:
            return
        name = d.toggle(number)
        if name == "comments":
            self.ensure_comments()
        self.redraw()

    def ensure_comments(self) -> None:
        """Read the comments of the open pane, only while their section is open."""
        d = self.detail
        if d is None or d.data is None or not d.comments_open:
            return
        site, key = d.data.site, d.data.key
        ckey = (site, key, d.data.updated)
        cached = self.comment_cache.get(ckey)
        if cached is not None:
            d.comments_key = ckey
            d.set_comments(cached)
            return
        if d.comments_loading and d.comments_key == ckey:
            return
        keep = d.comments if d.comments_key == ckey else None
        d.comments_key = ckey
        d.set_comments(keep, loading=True)
        self._comment_gen += 1
        generation, epoch = self._comment_gen, self._comment_epoch

        def work() -> None:
            got: detail.Comments | None = None
            error = ""
            try:
                got = detail.load_comments(self.ctx.cfg, site, key)
            except TqError as exc:
                error = _safe(f"comments unavailable: {exc.message}")
            except gateway.Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - a failed read never ends the UI
                error = f"comments unavailable: internal error ({type(exc).__name__})"
            self._deliver(self._comments_loaded, generation, epoch, ckey, got, error)

        self._run_thread(work, "comments", exclusive=True)

    def _comments_loaded(
        self,
        generation: int,
        epoch: int,
        ckey: tuple[str, str, str],
        got: detail.Comments | None,
        error: str,
    ) -> None:
        if generation != self._comment_gen:
            return
        d = self.detail
        if epoch != self._comment_epoch:  # a refresh cleared the cache while this read ran
            if d is not None:
                d.comments_key = None
                d.set_comments()
                self.ensure_comments()
            return
        if got is not None:
            self.comment_cache.put(ckey, got)
        if d is None or d.comments_key != ckey:
            return
        d.set_comments(got, error=error)
        self.redraw()

    def detail_status_text(self) -> str:
        d = self.detail
        if self.message:
            text = self.message
        else:
            text = f"{d.ref if d else ''}  esc back  1-6 sections  r re-read  ? help"
        return f"{text}  [refreshing]" if self._refreshing else text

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
