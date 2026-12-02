"""The two widgets that draw text: a one-line bar and the ticket table (needs Textual).

Both build their lines themselves from plain strings (``Segment``s), so nothing a ticket says is
ever parsed as markup, and every cell goes through ``cells.fit`` first. No colour is set: only
text styles (bold, reverse, dim, underline), so the terminal's own colours and background show and
``NO_COLOR`` costs nothing.
"""

from __future__ import annotations

from rich.segment import Segment
from rich.style import Style
from textual.strip import Strip
from textual.widget import Widget

from . import cells, columns
from .state import ListState

PLAIN = Style()
BOLD = Style(bold=True)
HEADER = Style(bold=True, underline=True)
HEADER_CURSOR = Style(bold=True, underline=True, reverse=True)
CURSOR = Style(reverse=True)
DIM = Style(dim=True)


def line_strip(text: str, width: int, style: Style = PLAIN) -> Strip:
    """One line of exactly ``width`` cells from untrusted ``text`` (never parsed as markup)."""
    shown = cells.pad(cells.fit(text, width), width)
    return Strip([Segment(shown, style)]).adjust_cell_length(width, style)


class TextBar(Widget):
    """A one-line (or taller, scrolled by ``top``) block of plain text."""

    DEFAULT_CSS = """
    TextBar { height: 1; width: 1fr; }
    """

    def __init__(self, text: str = "", *, style: Style = PLAIN, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._text = text
        self._style = style

    @property
    def text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self.refresh()

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        return line_strip(self._text if y == 0 else "", width, self._style)


class LinesView(Widget):
    """Several lines of plain text with a vertical scroll position (the help, the board list)."""

    DEFAULT_CSS = """
    LinesView { height: 1fr; width: 1fr; }
    """

    def __init__(self, lines: list[str], **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.lines = lines
        self.top = 0

    def scroll_lines(self, delta: int) -> None:
        room = max(0, len(self.lines) - max(1, self.size.height))
        self.top = max(0, min(room, self.top + delta))
        self.refresh()

    def render_line(self, y: int) -> Strip:
        i = self.top + y
        text = self.lines[i] if 0 <= i < len(self.lines) else ""
        return line_strip(text, self.size.width)


class TicketTable(Widget, can_focus=False):
    """The sticky header and the visible window of the rows of a ``ListState``."""

    DEFAULT_CSS = """
    TicketTable { height: 1fr; width: 1fr; }
    """

    def __init__(self, state: ListState, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.state = state
        self.empty = "loading..."  # what to say when there is no row

    @property
    def data_height(self) -> int:
        return max(1, self.size.height - 1)

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        st = self.state
        lay = st.layout(width)
        if y == 0:
            return self._header(lay, width)
        index = st.top + y - 1
        if not st.rows:
            return line_strip(self.empty if y == 1 else "", width, DIM if y == 1 else PLAIN)
        if index >= len(st.rows):
            return line_strip("", width)
        row = st.rows[index]
        texts = {c: columns.cell_text(row, c, note=st.note(row)) for c in lay.ids()}
        style = CURSOR if index == st.cursor else (PLAIN if row.eligible else DIM)
        return self._strip(lay, texts, width, style, {})

    def _header(self, lay: columns.Layout, width: int) -> Strip:
        st = self.state
        texts = {c: columns.header_text(c, arrow=st.arrow(c)) for c in lay.ids()}
        special: dict[str, Style] = {}
        if st.header_column is not None:
            special[st.header_column] = HEADER_CURSOR
        return self._strip(lay, texts, width, HEADER, special)

    @staticmethod
    def _strip(
        lay: columns.Layout,
        texts: dict[str, str],
        width: int,
        style: Style,
        special: dict[str, Style],
    ) -> Strip:
        segments: list[Segment] = []
        x = 0
        for slot, text in columns.slot_texts(lay, texts):
            if slot.x > x:
                segments.append(Segment(" " * (slot.x - x), style))
            segments.append(Segment(text, special.get(slot.column, style)))
            x = slot.x + slot.width
        return Strip(segments).adjust_cell_length(width, style)

    def refresh_table(self) -> None:
        self.state.fit_view(self.data_height)
        self.refresh()


class DetailView(Widget, can_focus=False):
    """The laid-out lines of the app's ``DetailState`` from its scroll position (needs Textual)."""

    DEFAULT_CSS = """
    DetailView { height: 1fr; width: 1fr; }
    """

    def render_line(self, y: int) -> Strip:
        state = self.app.detail  # type: ignore[attr-defined]
        width = self.size.width
        if state is None:
            return line_strip("", width)
        lines = state.lines(width)
        i = state.top + y
        if not 0 <= i < len(lines):
            return line_strip("", width)
        text, header = lines[i]
        return line_strip(text, width, HEADER if header else PLAIN)
