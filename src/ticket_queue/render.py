"""Sanitizing of untrusted text (docs/interface.md, Trust boundary) and display width.

Ticket text, reasons, files and argv are untrusted. Before any of it reaches a terminal, a prompt
or a log line it goes through here: control, format, surrogate, private-use, unassigned,
line/paragraph-separator and non-ASCII space characters, plus a few invisible fillers and
variation selectors, become ``<U+XXXX>`` markers (at least four hex digits). The marker is a
display convention, never an escape: nothing here unescapes.

This module imports nothing from the package, so ``exitcodes`` and ``cli`` can use it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator

ELLIPSIS = "…"
MAX_COMBINING_RUN = 4  # more combining marks in a row are marked (zalgo text)

_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
# Invisible or layout-altering characters that are not in those categories: Hangul and halfwidth
# Hangul fillers, the blank braille pattern, the combining grapheme joiner, Mongolian free
# variation selectors, variation selectors and their supplement, and the Khmer inherent vowels.
_EXTRA_UNSAFE = frozenset(
    {0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800, 0x034F, 0x17B4, 0x17B5}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
)


def _marker(ch: str) -> str:
    return f"<U+{ord(ch):04X}>"


def _is_unsafe(ch: str) -> bool:
    if ch == " ":
        return False
    cp = ord(ch)
    if cp < 0x7F:
        return cp < 0x20
    if cp in _EXTRA_UNSAFE:
        return True
    cat = unicodedata.category(ch)
    return cat in _UNSAFE_CATEGORIES or cat == "Zs"


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    """Terminal columns of ``text``: wide and full-width characters take two, marks none."""
    return sum(_char_width(ch) for ch in text)


def _tokens(line: str) -> Iterator[tuple[str, int]]:
    """Yield ``(text, width)`` per displayed unit: a character or one atomic marker."""
    run = 0
    for ch in line:
        if _is_unsafe(ch):
            run = 0
            marker = _marker(ch)
            yield marker, len(marker)
            continue
        width = _char_width(ch)
        if width == 0:
            run += 1
            if run > MAX_COMBINING_RUN:
                marker = _marker(ch)
                yield marker, len(marker)
                continue
        else:
            run = 0
        yield ch, width


def _render(
    text: str, *, multiline: bool, max_chars: int | None, max_line_width: int | None
) -> str:
    if not isinstance(text, str):
        raise TypeError(f"sanitize needs str, not {type(text).__name__}")
    if max_chars is not None and max_chars <= 0:
        return ""
    toks: list[str] = []
    n = 0  # characters of output so far
    cut = False
    for li, line in enumerate(text.split("\n") if multiline else [text]):
        if li:
            toks.append("\n")
            n += 1
        line_toks: list[tuple[str, int]] = []
        width = 0
        width_cut = False
        no_room = max_line_width is not None and max_line_width <= 0
        for tok, w in () if no_room else _tokens(line):
            line_toks.append((tok, w))
            width += w
            n += len(tok)
            if max_line_width is not None and width > max_line_width:
                width_cut = True
                break
            if max_chars is not None and n > max_chars:
                break
        if width_cut:
            assert max_line_width is not None
            while line_toks and width > max_line_width - 1:
                tok, w = line_toks.pop()
                width -= w
                n -= len(tok)
            line_toks.append((ELLIPSIS, 1))
            n += 1
        toks.extend(t for t, _ in line_toks)
        if max_chars is not None and n > max_chars:
            cut = True
            break
    if cut:
        assert max_chars is not None
        while toks and n > max_chars - 1:
            n -= len(toks.pop())
        toks.append(ELLIPSIS)
    return "".join(toks)


def sanitize_line(text: str, *, max_chars: int | None = None) -> str:
    """One line of untrusted text: every unsafe character, newline and tab included, is marked.

    ``max_chars`` bounds the output (markers are atomic); a longer text ends with an ellipsis.
    """
    if text.__class__ is str and text.isascii() and text.isprintable():
        # printable ASCII (0x20-0x7E) is never marked and has width 1: only the cut can change it
        if max_chars is None or len(text) <= max_chars:
            return text
    return _render(text, multiline=False, max_chars=max_chars, max_line_width=None)


def sanitize_text(
    text: str, *, max_chars: int | None = None, max_line_width: int | None = None
) -> str:
    """Untrusted multi-line text: like ``sanitize_line`` but ``\\n`` is kept as the line break.

    ``max_line_width`` cuts each line to that many terminal columns (wide characters count two)
    with an ellipsis; a carriage return, tab or any other control character is marked.
    """
    return _render(text, multiline=True, max_chars=max_chars, max_line_width=max_line_width)


# --- tag neutralization --------------------------------------------------------------------------

_LT = "<\uff1c\ufe64"  # the less-than sign and the two characters NFKC folds into it
_SLASHES = "/\uff0f\u2215"  # the solidus, its NFKC fold and the division slash
_LOOKAHEAD = 12  # source characters examined after the gaps; the name is 9 letters long
_BRACKET = re.compile(f"[{_LT}]")
_GAP = re.compile("[ \n]*")  # sanitize_text already marked tabs and every other control
_NAME = "untrusted"


def neutralize_untrusted(text: str) -> str:
    """Sanitize multi-line ``text`` and break every ``<untrusted`` / ``</untrusted`` shape in it.

    Prompts wrap ticket text in ``<untrusted>`` tags; the text must not be able to close (or
    reopen) the block. After each opening angle bracket (``<``, full-width or small), blanks and
    newlines, one optional slash (``/``, full-width or the division slash) and more blanks, the
    next characters are NFKC-folded and case-folded; when they start with ``untrusted`` (so
    full-width, circled, mathematical, modifier or long-s letters count) the bracket becomes a
    ``<U+XXXX>`` marker. Control and invisible characters are marked first, so they cannot split
    the name. Each gap is scanned once, so the time is linear.
    """
    clean = sanitize_text(text)
    out: list[str] = []
    last = 0
    for m in _BRACKET.finditer(clean):
        i = _GAP.match(clean, m.end()).end()  # type: ignore[union-attr]
        if i < len(clean) and clean[i] in _SLASHES:
            i = _GAP.match(clean, i + 1).end()  # type: ignore[union-attr]
        folded = unicodedata.normalize("NFKC", clean[i : i + _LOOKAHEAD]).casefold()
        if folded.startswith(_NAME):
            out.append(clean[last : m.start()])
            out.append(_marker(clean[m.start()]))
            last = m.end()
    out.append(clean[last:])
    return "".join(out)
