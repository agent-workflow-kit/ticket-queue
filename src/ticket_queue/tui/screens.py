"""The screens of ``browse``: list, query panel, filter line and help (needs Textual).

Screens only turn keys into calls on the app (``BrowseApp``) and draw what the app's ``ListState``
holds; the data work is in ``snapshot`` and ``state``, which a test can drive without a terminal.
"""

from __future__ import annotations

from dataclasses import dataclass

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Checkbox, Input

from .. import views
from ..exitcodes import TqError
from . import bindings, queryform
from .snapshot import Snapshot
from .widgets import BOLD, DIM, DetailView, LinesView, TextBar, TicketTable

FORM_NOTE = "The form cannot show this query: edit it in the line."
PREVIEW_DELAY = 0.25  # seconds the panel waits after a keystroke before it counts matches


def _binds(context: str) -> list[Binding]:
    return [Binding(key, action, show=False) for key, action in bindings.keys_for(context)]


class ListScreen(Screen[None]):
    """The tabs, the table, the query line and the status line."""

    BINDINGS = _binds(bindings.LIST)
    DEFAULT_CSS = """
    ListScreen { overflow: hidden hidden; }
    """

    def compose(self) -> ComposeResult:
        yield TextBar(id="tabs", style=BOLD)
        yield TicketTable(self.app.state, id="table")  # type: ignore[attr-defined]
        yield TextBar(id="query", style=DIM)
        yield TextBar(id="status", style=BOLD)

    @property
    def table(self) -> TicketTable:
        return self.query_one("#table", TicketTable)

    def on_resize(self) -> None:
        self.redraw()

    def redraw(self) -> None:
        app = self.app
        self.query_one("#tabs", TextBar).set_text(app.tabs_text())  # type: ignore[attr-defined]
        self.query_one("#query", TextBar).set_text(app.query_text())  # type: ignore[attr-defined]
        self.query_one("#status", TextBar).set_text(app.status_text())  # type: ignore[attr-defined]
        table = self.table
        table.empty = app.empty_text()  # type: ignore[attr-defined]
        table.refresh_table()

    # -- actions (each one is a row of bindings.BINDINGS) -------------------------------------

    def _move(self, delta: int) -> None:
        st = self.app.state  # type: ignore[attr-defined]
        if st.header_cursor is None:
            st.move(delta)
            self.redraw()

    def action_cursor_up(self) -> None:
        self._move(-1)

    def action_cursor_down(self) -> None:
        self._move(1)

    def action_page_up(self) -> None:
        self._move(-self.table.data_height)

    def action_page_down(self) -> None:
        self._move(self.table.data_height)

    def action_cursor_home(self) -> None:
        self._move(-(10**9))

    def action_cursor_end(self) -> None:
        self._move(10**9)

    def _sideways(self, delta: int) -> None:
        st = self.app.state  # type: ignore[attr-defined]
        if st.header_cursor is None:
            st.scroll_columns(delta)
        else:
            st.move_header(delta)
        self.redraw()

    def action_scroll_left(self) -> None:
        self._sideways(-1)

    def action_scroll_right(self) -> None:
        self._sideways(1)

    def action_header_cursor(self) -> None:
        self.app.state.toggle_header()  # type: ignore[attr-defined]
        self.redraw()

    def action_leave_header(self) -> None:
        st = self.app.state  # type: ignore[attr-defined]
        if st.header_cursor is not None:
            st.toggle_header()
        self.app.clear_message()  # type: ignore[attr-defined]
        self.redraw()

    def action_activate(self) -> None:
        st = self.app.state  # type: ignore[attr-defined]
        column = st.header_column
        if column is not None:
            st.sort_on(column)
            self.redraw()
        else:
            self.app.open_detail()  # type: ignore[attr-defined]

    def action_sort_header(self) -> None:
        st = self.app.state  # type: ignore[attr-defined]
        column = st.header_column
        if column is not None:
            st.sort_on(column)
            self.redraw()

    def action_reread(self) -> None:
        self.app.reread()  # type: ignore[attr-defined]

    def action_refresh(self) -> None:
        self.app.start_refresh()  # type: ignore[attr-defined]

    def action_act(self, name: str) -> None:
        self.app.act(name)  # type: ignore[attr-defined]

    def action_next_board(self) -> None:
        self.app.switch_board(1)  # type: ignore[attr-defined]

    def action_previous_board(self) -> None:
        self.app.switch_board(-1)  # type: ignore[attr-defined]

    def action_toggle_ineligible(self) -> None:
        self.app.toggle_all()  # type: ignore[attr-defined]

    def action_filter(self) -> None:
        self.app.open_filter()  # type: ignore[attr-defined]

    def action_query_panel(self) -> None:
        self.app.open_panel()  # type: ignore[attr-defined]


class DetailScreen(Screen[None]):
    """``enter``: the detail pane of the highlighted ticket (sections 1 to 6) and a status line."""

    BINDINGS = _binds(bindings.DETAIL)
    DEFAULT_CSS = """
    DetailScreen { overflow: hidden hidden; }
    """

    def compose(self) -> ComposeResult:
        yield DetailView(id="pane")
        yield TextBar(id="dstatus", style=BOLD)

    @property
    def pane(self) -> DetailView:
        return self.query_one("#pane", DetailView)

    def on_resize(self) -> None:
        self.redraw()

    def redraw(self) -> None:
        state = self.app.detail  # type: ignore[attr-defined]
        pane = self.pane
        if state is not None:
            state.scroll(0, height=pane.size.height, width=pane.size.width)  # keep it in range
        self.query_one("#dstatus", TextBar).set_text(self.app.detail_status_text())  # type: ignore[attr-defined]
        pane.refresh()

    def action_close(self) -> None:
        self.app.close_detail()  # type: ignore[attr-defined]

    def action_section(self, number: int) -> None:
        self.app.toggle_section(number)  # type: ignore[attr-defined]

    def action_scroll(self, delta: int) -> None:
        state = self.app.detail  # type: ignore[attr-defined]
        if state is not None:
            pane = self.pane
            state.scroll(delta, height=pane.size.height, width=pane.size.width)
            self.redraw()

    def action_page(self, direction: int) -> None:
        self.action_scroll(direction * max(1, self.pane.size.height - 1))

    def action_reread(self) -> None:
        self.app.reread()  # type: ignore[attr-defined]

    def action_refresh(self) -> None:
        self.app.start_refresh()  # type: ignore[attr-defined]

    def action_act(self, name: str) -> None:
        self.app.act(name)  # type: ignore[attr-defined]


class FilterScreen(ModalScreen[str | None]):
    """``/``: one line of text; enter applies it (empty clears), escape cancels."""

    BINDINGS = [Binding("escape", "cancel", show=False)]
    DEFAULT_CSS = """
    FilterScreen { align: center bottom; }
    FilterScreen Input { width: 1fr; }
    """

    def __init__(self, current: str) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        yield Input(
            value=self._current, placeholder="filter: title, key or label contains", id="filter"
        )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class HelpScreen(ModalScreen[None]):
    """``?``: the bindings table, printed from ``bindings.BINDINGS``."""

    BINDINGS = _binds(bindings.HELP)

    def compose(self) -> ComposeResult:
        yield LinesView(bindings.help_lines(), id="help")

    def action_close(self) -> None:
        self.dismiss(None)

    def action_scroll(self, delta: int) -> None:
        self.query_one("#help", LinesView).scroll_lines(delta)


class ConfirmScreen(ModalScreen[bool]):
    """``U``: the claim about to be force-released.

    ``y`` confirms; ``n`` and escape keep it; any other key does nothing.
    """

    BINDINGS = _binds(bindings.CONFIRM)

    def __init__(self, lines: list[str]) -> None:
        super().__init__()
        self.shown_lines = lines

    def compose(self) -> ComposeResult:
        yield LinesView(self.shown_lines, id="confirm")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class NamePrompt(ModalScreen[str | None]):
    """One line for a view's name: enter confirms (the caller validates), escape cancels."""

    BINDINGS = _binds(bindings.NAME)
    DEFAULT_CSS = """
    NamePrompt { align: center bottom; }
    NamePrompt Input { width: 1fr; }
    """

    def __init__(self, current: str, placeholder: str) -> None:
        super().__init__()
        self._current = current
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        yield Input(value=self._current, placeholder=self._placeholder, id="name")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ViewsScreen(ModalScreen[str | None]):
    """``v`` in the query panel: the saved views, one per line, a cursor and a message line.

    ``enter`` dismisses with the highlighted view's query (the panel applies it); rename and
    delete go through the app, which writes ``config.d/50-views.yaml`` and reloads the set.
    """

    BINDINGS = _binds(bindings.VIEWS)
    DEFAULT_CSS = """
    ViewsScreen { align: center top; }
    ViewsScreen Vertical { width: 1fr; height: 1fr; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.cursor = 0
        self.message = ""
        self._pending_delete = ""

    def compose(self) -> ComposeResult:
        with Vertical():
            yield TextBar("Saved views", style=BOLD)
            yield LinesView([], id="list")
            yield TextBar(id="vmsg")

    def on_mount(self) -> None:
        self.refresh_list()

    @property
    def names(self) -> list[str]:
        return [v.name for v in self.app.saved_views().views]  # type: ignore[attr-defined]

    def refresh_list(self) -> None:
        found = self.app.saved_views()  # type: ignore[attr-defined]
        self.cursor = max(0, min(self.cursor, len(found.views) - 1))
        lines: list[str] = []
        if not found.views:
            lines.append("no saved views (s in the query panel saves the query line)")
        for i, v in enumerate(found.views):
            mark = ">" if i == self.cursor else " "
            where = "" if v.source == views.OWN_SOURCE else f"  [{v.source}]"
            lines.append(f"{mark} {v.name}: {v.query}{where}")
        if found.notes:
            lines.append("")
            lines.extend(f"note: {n}" for n in found.notes)
        self.query_one("#list", LinesView).lines = lines
        self.query_one("#list", LinesView).refresh()
        self.query_one("#vmsg", TextBar).set_text(self.message)

    def _say(self, message: str) -> None:
        self.message = message
        self.query_one("#vmsg", TextBar).set_text(message)

    def _current(self) -> str | None:
        names = self.names
        return names[self.cursor] if names else None

    def action_move(self, delta: int) -> None:
        self._pending_delete = ""
        self.cursor = max(0, min(len(self.names) - 1, self.cursor + delta))
        self._say("")
        self.refresh_list()

    def action_apply(self) -> None:
        self._pending_delete = ""
        found = self.app.saved_views().find(self._current() or "")  # type: ignore[attr-defined]
        if found is None:
            self._say("there is no view to apply")
            return
        self.dismiss(found.query)

    def action_rename(self) -> None:
        self._pending_delete = ""
        name = self._current()
        if name is None:
            self._say("there is no view to rename")
            return

        def done(new: str | None) -> None:
            if new is not None:
                self._say(self.app.rename_view(name, new))  # type: ignore[attr-defined]
                self.refresh_list()

        self.app.push_screen(NamePrompt(name, "new name"), done)

    def action_delete(self) -> None:
        name = self._current()
        if name is None:
            self._say("there is no view to delete")
            return
        self._pending_delete = name
        self._say(f"delete the view {name!r}? y confirms, any other key keeps it")

    def action_confirm_delete(self) -> None:
        name, self._pending_delete = self._pending_delete, ""
        if name:
            self._say(self.app.delete_view(name))  # type: ignore[attr-defined]
            self.refresh_list()

    def on_key(self, event: events.Key) -> None:
        # Any key but the confirmation cancels a pending delete (the table's keys run as well).
        if self._pending_delete and event.key not in ("y", "x"):
            self._pending_delete = ""
            self._say("kept")

    def action_close(self) -> None:
        self.dismiss(None)


@dataclass(frozen=True)
class PanelResult:
    query: str


FORM_INPUTS = (
    ("text", "text: title, key or label contains"),
    ("project", "project: key prefix, e.g. AB"),
    ("status", "status name"),
    ("assignee", "assignee display name"),
    ("label", "label"),
    ("sprint", "sprint name"),
    ("order", "order by field, e.g. score or updated"),
)


class QueryPanel(ModalScreen[PanelResult | None]):
    """``F``: the form and the query line kept in sync, with counts, presets and the actions."""

    BINDINGS = _binds(bindings.PANEL)
    DEFAULT_CSS = """
    QueryPanel { align: center top; }
    QueryPanel Vertical { width: 1fr; height: 1fr; overflow-y: auto; }
    QueryPanel Input { width: 1fr; }
    QueryPanel Horizontal { height: auto; width: 1fr; }
    """

    def __init__(self, text: str, default: str, snapshot: Snapshot | None, history: list[str]):
        super().__init__()
        self._initial = text
        self._default = default
        self._snapshot = snapshot
        self._history = history
        self._cursor = -1  # the history entry shown (-1: the text being edited)
        self._draft = ""  # the text being edited, kept while a history entry is shown
        self._form_on = True  # False while the line says more than the form can show
        self._pending: dict[str, object] = {}  # widget id -> the value set from code
        self._timer = None
        self.error = ""
        self.counts = ""

    def compose(self) -> ComposeResult:
        with Vertical():  # not VerticalScroll: its up and down keys would eat the history keys
            yield TextBar("Query panel: form and query line stay in sync", style=BOLD)
            for name, hint in FORM_INPUTS:
                yield Input(placeholder=hint, id=f"f-{name}")
            with Horizontal():
                for flag in queryform.FLAGS:
                    yield Checkbox(flag, id=f"c-{flag}")
                yield Checkbox("desc", id="c-desc")
            yield TextBar(FORM_NOTE, id="form-note", style=DIM)
            yield Input(value=self._initial, placeholder="query", id="q")
            yield TextBar(id="counts")
            yield TextBar("Boards (read-only): source and scope", style=BOLD)
            yield LinesView(self._board_lines(), id="boards")
            with Horizontal():
                yield Button("Apply", id="apply", variant="primary")
                yield Button("Cancel", id="cancel")
                yield Button("Reset", id="reset")
                yield Button("Reset to default", id="reset-default")
                yield Button("Write default (D)", id="write-default")
            with Horizontal():
                yield Button("Views (v)", id="views")
                yield Button("Save as view (s)", id="save-view")

    def on_mount(self) -> None:
        self._load_form(self._initial)
        self.query_one("#q", Input).focus()
        self._schedule_preview()

    # -- the boards ---------------------------------------------------------------------------

    def _board_lines(self) -> list[str]:
        if self._snapshot is None:
            return []
        out: list[str] = []
        for b in self._snapshot.boards:
            scope = "; ".join(
                f"{k}={','.join(map(str, v)) if isinstance(v, list) else v}"
                for k, v in sorted(b.source.items())
            )
            out.append(f"{b.name} ({b.site or '-'}) {b.status}: {scope or '-'}")
        return out

    # -- form and line ------------------------------------------------------------------------

    def current_form(self) -> queryform.Form:
        values = {n: self.query_one(f"#f-{n}", Input).value for n, _ in FORM_INPUTS}
        flags = frozenset(f for f in queryform.FLAGS if self.query_one(f"#c-{f}", Checkbox).value)
        return queryform.Form(
            text=values["text"],
            project=values["project"],
            status=values["status"],
            assignee=values["assignee"],
            label=values["label"],
            sprint=values["sprint"],
            flags=flags,
            order=values["order"].strip(),
            desc=self.query_one("#c-desc", Checkbox).value,
        )

    def _set(self, widget_id: str, value: object) -> None:
        widget = self.query_one(f"#{widget_id}")
        if getattr(widget, "value", None) != value:
            self._pending[widget_id] = value
            widget.value = value  # type: ignore[attr-defined]

    def _load_form(self, text: str) -> None:
        """Show ``text`` in the form, or, when the form cannot say it, clear and disable the form
        (a form edit would otherwise rewrite the whole line and drop what the form cannot show)."""
        form = queryform.from_text(text)
        self._form_on = form is not None
        shown = form or queryform.Form()
        for name, _ in FORM_INPUTS:
            self._set(f"f-{name}", getattr(shown, name))
            self.query_one(f"#f-{name}", Input).disabled = form is None
        for flag in queryform.FLAGS:
            self._set(f"c-{flag}", flag in shown.flags)
            self.query_one(f"#c-{flag}", Checkbox).disabled = form is None
        self._set("c-desc", shown.desc)
        self.query_one("#c-desc", Checkbox).disabled = form is None
        self.query_one("#form-note", TextBar).display = form is None

    def _echo(self, widget_id: str, value: object) -> bool:
        """True when a change event is only the echo of a value this screen set."""
        if widget_id in self._pending and self._pending[widget_id] == value:
            del self._pending[widget_id]
            return True
        self._pending.pop(widget_id, None)
        return False

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        widget_id = event.input.id or ""
        if self._echo(widget_id, event.value):
            return
        if widget_id == "q":
            self._cursor = -1
            self._load_form(event.value)
        else:
            self._from_form()
        self._schedule_preview()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        if self._echo(event.checkbox.id or "", event.value):
            return
        self._from_form()
        self._schedule_preview()

    def _from_form(self) -> None:
        if not self._form_on:
            return
        self._set("q", queryform.to_text(self.current_form()))

    @property
    def text(self) -> str:
        return self.query_one("#q", Input).value

    # -- counts -------------------------------------------------------------------------------

    def _schedule_preview(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_timer(PREVIEW_DELAY, self.preview)

    def preview(self) -> None:
        self._timer = None
        text = self.text
        self.app.preview_query(text, self._show_counts)  # type: ignore[attr-defined]

    def _show_counts(
        self, text: str, matched: int, unknown: int, universe: int, error: str
    ) -> None:
        if text != self.text:
            return  # an older answer
        self.error = error
        self.counts = (
            f"error: {error}" if error else f"matches {matched} of {universe}, {unknown} unknown"
        )
        self.query_one("#counts", TextBar).set_text(self.counts)

    # -- actions ------------------------------------------------------------------------------

    def action_preset(self, key: str) -> None:
        if isinstance(self.focused, Input):
            return
        self._set("q", queryform.PRESETS[key])
        self._load_form(queryform.PRESETS[key])
        self._schedule_preview()

    def action_history(self, step: int) -> None:
        if not self._history:
            return
        before = self._cursor
        if before == -1:
            self._draft = self.text  # what is being edited comes back on the way down
        self._cursor = max(-1, min(len(self._history) - 1, before + step))
        if self._cursor == before:
            return
        text = self._draft if self._cursor == -1 else self._history[self._cursor]
        self._set("q", text)
        self._load_form(text)
        self._schedule_preview()

    def action_write_default(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.app.write_default(self.text, self._show_message)  # type: ignore[attr-defined]

    def _show_message(self, message: str) -> None:
        self.query_one("#counts", TextBar).set_text(message)

    def action_views(self) -> None:
        if isinstance(self.focused, Input):
            return
        self._pick_view()

    def action_save_view(self) -> None:
        if isinstance(self.focused, Input):
            return
        self._ask_view_name()

    def _pick_view(self) -> None:
        def done(query: str | None) -> None:
            if query is not None:
                self._set("q", query)
                self._load_form(query)
                self._apply()  # the same check and the same result as Apply

        self.app.push_screen(ViewsScreen(), done)

    def _ask_view_name(self) -> None:
        text = self.text
        try:
            from ..query import parse

            parse(text)
        except TqError as exc:
            self._show_message(f"error: {exc.message}")
            return
        if not text.strip():
            self._show_message("error: there is no query to save")
            return

        def done(name: str | None) -> None:
            if name is not None:
                self.app.save_view(name, text, self._show_message)  # type: ignore[attr-defined]

        self.app.push_screen(NamePrompt("", "name for the view"), done)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _apply(self) -> None:
        try:
            from ..query import parse

            parse(self.text)
        except TqError as exc:
            self._show_message(f"error: {exc.message}")
            return
        self.dismiss(PanelResult(self.text))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._apply()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button.id
        if button == "apply":
            self._apply()
        elif button == "cancel":
            self.dismiss(None)
        elif button == "reset":
            self._set("q", "")
            self._load_form("")
            self._schedule_preview()
        elif button == "reset-default":
            self._set("q", self._default)
            self._load_form(self._default)
            self._schedule_preview()
        elif button == "write-default":
            self.app.write_default(self.text, self._show_message)  # type: ignore[attr-defined]
        elif button == "views":
            self._pick_view()
        elif button == "save-view":
            self._ask_view_name()
