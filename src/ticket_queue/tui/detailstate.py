"""The detail pane's state, scroll and layout (no Textual).

``DetailState`` is what the pane shows for one ticket: the stored row (shown at once), the data of
``detail.load`` once it answers, the lazily read comments, which sections are collapsed and the
scroll position. ``lines(width)`` lays everything out as safe lines of at most ``width`` cells
(``cells.wrap``: sanitized, never markup), cached per width and content version, and cut at
``detail.MAX_PANE_LINES`` lines so a huge text never costs more than that.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import cells, columns
from .detail import MAX_PANE_LINES, SECTIONS, TITLES, Comments, Detail
from .rows import Row

Line = tuple[str, bool]  # text, is a section header
_ROW_COLUMNS = ("title", "status", "pri", "est", "sprint", "age", "score", "pos", "flags")
_PER_LINE = 4000  # characters of one logical line that are wrapped


@dataclass
class DetailState:
    ref: str
    row: Row | None
    collapsed: set[str]
    data: Detail | None = None
    comments: Comments | None = None
    comments_error: str = ""
    comments_loading: bool = False
    comments_key: tuple[str, str, str] | None = None  # (site, key, updated) the comments belong to
    error: str = ""
    top: int = 0
    version: int = 0
    _cache: tuple[int, int, list[Line]] | None = field(default=None, repr=False)

    # -- state --------------------------------------------------------------------------------

    def touch(self) -> None:
        self.version += 1

    @property
    def comments_open(self) -> bool:
        return "comments" not in self.collapsed

    def toggle(self, number: int) -> str | None:
        """Open or collapse section ``number`` (1 to 6); its name, or None for another number."""
        if not 1 <= number <= len(SECTIONS):
            return None
        name = SECTIONS[number - 1]
        if name in self.collapsed:
            self.collapsed.discard(name)
        else:
            self.collapsed.add(name)
        self.touch()
        return name

    def set_data(self, data: Detail | None) -> None:
        self.data = data
        self.touch()

    def set_error(self, error: str) -> None:
        self.error = error
        self.touch()

    def set_comments(
        self, comments: Comments | None = None, *, error: str = "", loading: bool = False
    ) -> None:
        self.comments, self.comments_error, self.comments_loading = comments, error, loading
        self.touch()

    # -- layout -------------------------------------------------------------------------------

    def _row_lines(self) -> list[str]:
        row = self.row
        if row is None:
            return [self.ref]
        out = [row.ref]
        out += [f"{c}: {columns.cell_text(row, c) or '-'}" for c in _ROW_COLUMNS]
        if row.reasons:
            out.append("excluded: " + ", ".join(row.reasons))
        return out

    def _body(self, name: str) -> list[str]:
        if name == "comments":
            if self.comments_error:
                return [self.comments_error]
            if self.comments is not None:
                return list(self.comments.lines)
            return ["(loading...)"] if self.comments_loading else ["(not loaded)"]
        if self.data is None:
            if self.error:
                return [self.error] if name == "facts" else ["(unavailable)"]
            return self._row_lines() if name == "facts" else ["(loading...)"]
        return self.data.sections.get(name, [])

    def lines(self, width: int) -> list[Line]:
        cached = self._cache
        if cached is not None and cached[0] == width and cached[1] == self.version:
            return cached[2]
        out: list[Line] = []
        for number, name in enumerate(SECTIONS, start=1):
            if len(out) >= MAX_PANE_LINES:
                out.extend((w, False) for w in cells.wrap("(more lines are not shown)", width))
                break
            closed = name in self.collapsed
            out.append((f"{'+' if closed else '-'} {number} {TITLES[name]}", True))
            if closed:
                continue
            for text in self._body(name):
                out.extend((w, False) for w in cells.wrap(text, width, max_chars=_PER_LINE))
                if len(text) > _PER_LINE:
                    more = f"({len(text) - _PER_LINE} more characters)"
                    out.extend((w, False) for w in cells.wrap(more, width))
                if len(out) >= MAX_PANE_LINES:
                    break
            out.append(("", False))
        out = [(cells.fit(t, width) if h else t, h) for t, h in out]
        self._cache = (width, self.version, out)
        return out

    # -- scroll -------------------------------------------------------------------------------

    def scroll(self, delta: int, *, height: int, width: int) -> None:
        room = max(0, len(self.lines(width)) - max(1, height))
        self.top = max(0, min(room, self.top + delta))
