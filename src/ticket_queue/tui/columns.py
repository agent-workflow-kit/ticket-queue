"""The columns of the list: texts, natural widths and the layout for a terminal width.

No Textual. ``layout`` decides which columns show for a width and a horizontal offset (docs/
interface.md, TUI, List): ``key`` and ``note`` stay pinned, left and right scroll the others by
column, and at 10 columns or fewer only ``key`` shows. Every cell is made by ``cells.fit``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from ..query import UNKNOWN
from . import cells
from .rows import Row

# (id, header, widest natural width, right-aligned)
COLUMNS: tuple[tuple[str, str, int, bool], ...] = (
    ("key", "key", 16, False),
    ("note", "note", 20, False),
    ("score", "score", 7, True),
    ("pos", "pos", 4, True),
    ("title", "title", 60, False),
    ("status", "status", 14, False),
    ("pri", "pri", 8, False),
    ("est", "est", 5, True),
    ("sprint", "sprint", 14, False),
    ("age", "age", 5, True),
    ("flags", "flags", 16, False),
)
IDS = tuple(c[0] for c in COLUMNS)
PINNED = ("key", "note")
SCROLLING = IDS[2:]
SORTABLE = tuple(c for c in IDS if c != "note")
ONLY_KEY_AT = 10
UNKNOWN_CELL = "?"
_HEADER = {c[0]: c[1] for c in COLUMNS}
_CAP = {c[0]: c[2] for c in COLUMNS}
_RIGHT = {c[0]: c[3] for c in COLUMNS}


def age_text(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "<0"
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds // 60}m"


def _number(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return UNKNOWN_CELL
    d = Decimal(value) if not isinstance(value, Decimal) else value
    if not d.is_finite() or d.adjusted() > 15 or d.adjusted() < -6:
        return UNKNOWN_CELL
    return format(d.normalize(), "f")


def note_text(row: Row, *, changed: bool, refreshing: bool = False) -> str:
    """``[refreshing]``, ``[stale: <code>]`` and ``[changed]`` for a row, space separated."""
    parts: list[str] = []
    if refreshing:
        parts.append("[refreshing]")
    if row.stale_code is not None:
        parts.append(f"[stale: {row.stale_code}]")
    if changed:
        parts.append("[changed]")
    return " ".join(parts)


def cell_text(row: Row, column: str, *, note: str = "") -> str:
    """The unsafe-until-fitted text of one cell (``cells.fit`` makes it printable)."""
    if column == "note":
        return note
    if column == "flags":
        return row.flags
    value = row.values.get(column)
    if value is UNKNOWN:
        return UNKNOWN_CELL
    if value is None:
        return ""
    if column == "score":
        return _number_fixed(value)
    if column in ("pos", "est"):
        return _number(value)
    if column == "age":
        return age_text(value) if isinstance(value, timedelta) else UNKNOWN_CELL
    return str(value)


def _number_fixed(value: object) -> str:
    if isinstance(value, Decimal) and value.is_finite() and abs(value.adjusted()) <= 15:
        return f"{value:.2f}"
    return UNKNOWN_CELL


@dataclass(frozen=True)
class Slot:
    column: str
    x: int
    width: int


@dataclass(frozen=True)
class Layout:
    slots: tuple[Slot, ...]
    total: int  # cells used (never more than the width asked for)

    def ids(self) -> list[str]:
        return [s.column for s in self.slots]


SAMPLE = 500  # rows looked at for the widths: a hint, so a huge pool costs no more
VALUE_TEXT = ("score", "pos", "title", "status", "pri", "est", "sprint", "age")


def natural_widths(rows: list[Row], notes_width: int) -> dict[str, int]:
    """The width each column would like: its widest cell (cut at its cap) or its header."""
    out = {c: len(_HEADER[c]) + 1 for c in IDS}
    for r in rows[:SAMPLE]:
        for c in VALUE_TEXT:
            out[c] = max(out[c], len(cell_text(r, c)))
        out["key"] = max(out["key"], len(r.key))
        out["flags"] = max(out["flags"], len(r.flags))
    out["note"] = notes_width
    return {c: min(_CAP[c], w) for c, w in out.items()}


def layout(widths: dict[str, int], width: int, offset: int) -> Layout:
    """The columns that fit ``width`` cells with the scrolling ones starting at ``offset``."""
    if width <= 0:
        return Layout((), 0)
    if width <= ONLY_KEY_AT:
        return Layout((Slot("key", 0, width),), width)
    slots: list[Slot] = []
    x = 0
    key_w = min(widths["key"], max(6, width // 3))
    slots.append(Slot("key", 0, key_w))
    x = key_w
    note_w = min(widths.get("note", 0), width // 3)
    if note_w > 0:
        slots.append(Slot("note", x + 1, note_w))
        x += 1 + note_w
    start = max(0, min(offset, len(SCROLLING) - 1))
    for column in SCROLLING[start:]:
        room = width - x - 1
        if room < 1:
            break
        want = widths[column]
        if want <= room:
            slots.append(Slot(column, x + 1, want))
            x += 1 + want
            continue
        if room >= 4:
            slots.append(Slot(column, x + 1, room))
            x += 1 + room
        break
    return Layout(tuple(slots), x)


def slot_texts(layout_: Layout, texts: dict[str, str]) -> list[tuple[Slot, str]]:
    """Each slot of the layout with its text fitted and padded to exactly its width."""
    return [
        (
            slot,
            cells.pad(
                cells.fit(texts.get(slot.column, ""), slot.width, from_left=slot.column == "key"),
                slot.width,
                right=_RIGHT[slot.column],
            ),
        )
        for slot in layout_.slots
    ]


def render_line(layout_: Layout, texts: dict[str, str], width: int) -> str:
    """One line of ``width`` cells: each slot's text fitted, padded, joined by single spaces."""
    out: list[str] = []
    x = 0
    for slot, text in slot_texts(layout_, texts):
        out.append(" " * (slot.x - x))
        out.append(text)
        x = slot.x + slot.width
    return "".join(out) + " " * max(0, width - x)


def header_text(column: str, *, arrow: str = "") -> str:
    return _HEADER[column] + arrow
