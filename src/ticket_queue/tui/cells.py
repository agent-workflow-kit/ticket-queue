"""One table cell of untrusted text: sanitized, cut to its width in terminal cells (no Textual).

Every string the list prints from a ticket goes through ``fit`` (docs/interface.md, TUI, List):
``render.sanitize_line`` marks control, format (bidirectional, zero-width), surrogate, private-use
and separator characters; a run of more than ``MAX_MARKS`` combining marks becomes one
``<marks>`` marker (zalgo text); the result is cut to ``width`` terminal cells, counted by
``rich.cells.cell_len`` (what Textual pads with; wide characters count two) and to at most
``CODE_POINTS_PER_CELL`` code points per cell, with an ellipsis. Markers are never cut in half.
The input is cut to a bounded length before any scan, so a hostile megabyte-long title costs the
same as a short one.
"""

from __future__ import annotations

import re
import unicodedata

from rich.cells import cell_len

from .. import render

MAX_MARKS = 3
CODE_POINTS_PER_CELL = 4
MARKS = "<marks>"
ELLIPSIS = render.ELLIPSIS

_TOKEN = re.compile(r"<U\+[0-9A-F]{4,6}>|<marks>|.", re.DOTALL)


def _is_mark(ch: str) -> bool:
    return unicodedata.combining(ch) != 0 or unicodedata.category(ch) in ("Mn", "Me")


def collapse_marks(text: str) -> str:
    """Replace every run of more than ``MAX_MARKS`` combining marks by one ``<marks>`` marker."""
    out: list[str] = []
    run: list[str] = []
    for ch in text:
        if _is_mark(ch):
            run.append(ch)
            continue
        if run:
            out.append("".join(run) if len(run) <= MAX_MARKS else MARKS)
            run = []
        out.append(ch)
    if run:
        out.append("".join(run) if len(run) <= MAX_MARKS else MARKS)
    return "".join(out)


def _width(token: str) -> int:
    """Terminal cells of one token, as Rich (and so Textual) counts them."""
    return cell_len(token)


def fit(text: str, width: int, *, from_left: bool = False) -> str:
    """``text`` as one safe line of at most ``width`` terminal cells (not padded).

    ``from_left`` cuts the start instead of the end (the ``key`` column), keeping the tail.
    """
    if width <= 0:
        return ""
    cap = width * CODE_POINTS_PER_CELL
    # Bound the work first: a marker of a control character is eight characters long, so keep a
    # margin of source characters. The tail is kept when cutting from the left.
    raw = text[-(cap + 8) :] if from_left else text[: cap + 8]
    tokens = _TOKEN.findall(render.sanitize_line(collapse_marks(raw)))
    total = sum(_width(t) for t in tokens)
    if total <= width and len(tokens) <= cap:
        return "".join(tokens)
    if width == 1:
        return ELLIPSIS
    room = min(width - 1, cap - 1)
    kept: list[str] = []
    used = 0
    for token in reversed(tokens) if from_left else tokens:
        w = _width(token)
        if used + w > room:
            break
        kept.append(token)
        used += w
    if from_left:
        kept.reverse()
        while kept and _width(kept[0]) == 0:  # no orphan combining mark at the cut
            kept.pop(0)
        return ELLIPSIS + "".join(kept)
    return "".join(kept) + ELLIPSIS


def pad(text: str, width: int, *, right: bool = False) -> str:
    """``text`` (already fitted) padded with spaces to exactly ``width`` cells."""
    gap = max(0, width - cell_len(text))
    return " " * gap + text if right else text + " " * gap


def _units(line: str, width: int) -> list[tuple[str, int]]:
    """The displayed units of one line with their cell widths, none wider than ``width``."""
    units: list[tuple[str, int]] = []
    for token in _TOKEN.findall(render.sanitize_line(collapse_marks(line))):
        w = _width(token)
        if w <= width:
            units.append((token, w))
            continue
        for ch in token:  # a marker wider than the line is split; a wide char cannot be
            cw = _width(ch)
            units.append((ch, cw) if cw <= width else ("?", 1))
    return units


def _wrap_line(line: str, width: int) -> list[str]:
    out: list[str] = []
    cur: list[tuple[str, int]] = []
    used = 0
    for unit in _units(line, width):
        token, w = unit
        dropped = False
        while used + w > width:  # a break can leave words that still do not leave room
            space = next((i for i in range(len(cur) - 1, -1, -1) if cur[i][0] == " "), None)
            if token == " ":
                out.append("".join(t for t, _ in cur))
                cur, used, dropped = [], 0, True
                break
            if space is not None and space > 0:
                out.append("".join(t for t, _ in cur[:space]))
                cur = cur[space + 1 :]
            else:
                out.append("".join(t for t, _ in cur))
                cur = []
            used = sum(x for _, x in cur)
        if dropped:
            continue
        cur.append(unit)
        used += w
    out.append("".join(t for t, _ in cur))
    return out


def wrap(text: str, width: int, *, max_chars: int | None = None) -> list[str]:
    """``text`` as safe lines of at most ``width`` terminal cells (never parsed as markup).

    Newlines break lines; a line breaks at its last space when it can and otherwise at the width.
    Every line goes through ``render.sanitize_line`` and ``collapse_marks`` (as ``fit``); a marker
    wider than the line is split and a character wider than the line becomes ``?``. ``max_chars``
    cuts the input first, so a huge text costs the same as the cut.
    """
    width = max(1, width)
    if max_chars is not None:
        text = text[:max_chars]
    out: list[str] = []
    for raw in text.split("\n"):
        out.extend(_wrap_line(raw, width))
    return out
