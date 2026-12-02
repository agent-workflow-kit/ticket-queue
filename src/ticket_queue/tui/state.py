"""The list's state: rows, cursor, scroll, sort, change markers (no Textual).

Everything a keypress changes lives here, so the widget only draws it and tests drive it without a
terminal. A new snapshot replaces the rows as a whole (``replace``): the cursor stays on the same
ticket (by ``site:KEY``; its row index when the ticket left the list), the column offset and the
header sort survive, and a row whose stored ``updated`` differs from the last value shown gets the
``[changed]`` marker until the cursor reaches it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import columns
from .rows import Row, sort_rows
from .snapshot import Snapshot

_MISSING = object()


@dataclass
class ListState:
    rows: list[Row] = field(default_factory=list)
    cursor: int = 0
    top: int = 0
    offset: int = 0  # the first scrolling column shown
    sort_column: str | None = None
    sort_desc: bool = False
    header_cursor: int | None = None  # an index into columns.SORTABLE while the header has focus
    changed: set[str] = field(default_factory=set)
    seen: dict[str, object] = field(default_factory=dict)
    widths: dict[str, int] = field(default_factory=dict)
    refreshing: bool = False  # a refresh is running: every row carries ``[refreshing]``

    # -- data ---------------------------------------------------------------------------------

    def replace(self, snapshot: Snapshot) -> None:
        """Show ``snapshot``; keep the cursor on its ticket and mark changed tickets."""
        keep = self.current_ref
        old_index = self.cursor
        rows = list(snapshot.rows)
        if self.sort_column is not None:
            rows = sort_rows(rows, self.sort_column, desc=self.sort_desc)
        self.rows = rows
        for r in rows:
            prev = self.seen.get(r.ref, _MISSING)
            if prev is _MISSING:
                self.seen[r.ref] = r.updated
            elif prev != r.updated:
                self.changed.add(r.ref)
        self.changed &= {r.ref for r in rows}
        found = None if keep is None else self.index_of(keep)
        self.cursor = found if found is not None else min(old_index, max(0, len(rows) - 1))
        self.widths = columns.natural_widths(rows, self._note_width())
        self._highlight()

    def set_refreshing(self, on: bool) -> None:
        if on != self.refreshing:
            self.refreshing = on
            self.widths = columns.natural_widths(self.rows, self._note_width())

    def _note_width(self) -> int:
        longest = len("[refreshing]") if self.refreshing else 0
        for r in self.rows:
            if r.stale_code is not None or r.ref in self.changed:
                longest = max(longest, len(self.note(r)))
        return min(longest, 20)

    def note(self, row: Row) -> str:
        return columns.note_text(row, changed=row.ref in self.changed, refreshing=self.refreshing)

    @property
    def current(self) -> Row | None:
        return self.rows[self.cursor] if 0 <= self.cursor < len(self.rows) else None

    @property
    def current_ref(self) -> str | None:
        row = self.current
        return None if row is None else row.ref

    def index_of(self, ref: str) -> int | None:
        for i, r in enumerate(self.rows):
            if r.ref == ref:
                return i
        return None

    def _highlight(self) -> None:
        row = self.current
        if row is not None:
            self.changed.discard(row.ref)
            self.seen[row.ref] = row.updated

    # -- the cursor ---------------------------------------------------------------------------

    def move(self, delta: int) -> None:
        if self.rows:
            self.cursor = max(0, min(len(self.rows) - 1, self.cursor + delta))
            self._highlight()

    def home(self) -> None:
        self.move(-len(self.rows))

    def end(self) -> None:
        self.move(len(self.rows))

    def focus_ticket(self, site: str | None, key: str) -> bool:
        """Put the cursor on ``key`` (of ``site`` when given); False when it is not listed."""
        for i, r in enumerate(self.rows):
            if r.key == key and (site is None or r.site == site):
                self.cursor = i
                self._highlight()
                return True
        return False

    def fit_view(self, height: int) -> None:
        """Scroll so that the cursor is inside ``height`` data lines (and no blank tail)."""
        height = max(1, height)
        if self.cursor < self.top:
            self.top = self.cursor
        elif self.cursor >= self.top + height:
            self.top = self.cursor - height + 1
        self.top = max(0, min(self.top, max(0, len(self.rows) - height)))

    # -- columns and the header ---------------------------------------------------------------

    def scroll_columns(self, delta: int) -> None:
        self.offset = max(0, min(len(columns.SCROLLING) - 1, self.offset + delta))

    def toggle_header(self) -> None:
        self.header_cursor = None if self.header_cursor is not None else 0

    def move_header(self, delta: int) -> None:
        if self.header_cursor is not None:
            n = len(columns.SORTABLE)
            self.header_cursor = max(0, min(n - 1, self.header_cursor + delta))
            self._reveal_header_column()

    def _reveal_header_column(self) -> None:
        """Scroll the columns so that the header cursor's column can be on screen."""
        if self.header_cursor is None:
            return
        column = columns.SORTABLE[self.header_cursor]
        if column in columns.SCROLLING:
            index = columns.SCROLLING.index(column)
            if index < self.offset:
                self.offset = index

    @property
    def header_column(self) -> str | None:
        return None if self.header_cursor is None else columns.SORTABLE[self.header_cursor]

    def sort_on(self, column: str) -> None:
        """Sort by ``column`` ascending; the same column again reverses."""
        keep = self.current_ref
        if self.sort_column == column:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_column, self.sort_desc = column, False
        self.rows = sort_rows(self.rows, column, desc=self.sort_desc)
        self._restore(keep)

    def clear_sort(self, snapshot: Snapshot | None = None) -> None:
        """Back to the query's order (the ranked order by default)."""
        keep = self.current_ref
        self.sort_column, self.sort_desc = None, False
        if snapshot is not None:
            self.rows = list(snapshot.rows)
        self._restore(keep)

    def _restore(self, ref: str | None) -> None:
        found = None if ref is None else self.index_of(ref)
        self.cursor = found if found is not None else 0
        self.top = 0

    # -- drawing ------------------------------------------------------------------------------

    def layout(self, width: int) -> columns.Layout:
        return columns.layout(self.widths or {c: 4 for c in columns.IDS}, width, self.offset)

    def arrow(self, column: str) -> str:
        if column != self.sort_column:
            return ""
        return "▼" if self.sort_desc else "▲"
