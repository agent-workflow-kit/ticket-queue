"""Query text validation and the hand-written tokenizer (no regex, one linear pass).

The query is untrusted. ``check_text`` refuses what cannot be shown or compared safely before
anything is tokenized; ``tokenize`` then reads ASCII words, quoted strings, numbers, durations
and punctuation, and nothing else. Every error is a ``TqError`` ``invalid_argument`` with reason
``bad_query`` and ``details.position`` (a 0-based character offset); a message never carries more
than a short sanitized snippet of the input.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Literal, NoReturn

from ..exitcodes import TqError

MAX_QUERY_CHARS = 1000
MAX_WORD = 200  # an unquoted word, or the text of a string literal
MAX_NUMBER_DIGITS = 18
MAX_DURATION_DIGITS = 6

_ALPHA = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_DIGITS = frozenset("0123456789")
_WORD_CHARS = _ALPHA | _DIGITS
_SEPARATORS = frozenset(" \t\n\r")
_FORBIDDEN = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_UNITS = ("w", "d", "h", "m")  # the order a duration must use them in

Kind = Literal["word", "string", "number", "duration", "(", ")", ",", "op", "end"]


@dataclass(frozen=True, slots=True)
class Token:
    kind: Kind
    value: str | Decimal | timedelta
    pos: int


def fail(message: str, pos: int | None = None) -> NoReturn:
    details = {} if pos is None else {"position": pos}
    raise TqError("invalid_argument", message, reason="bad_query", details=details)


def snippet(text: str, limit: int = 20) -> str:
    """The first ``limit`` characters, printable ASCII as is and every other one as ``<U+XXXX>``."""
    return "".join(ch if " " <= ch <= "~" else f"<U+{ord(ch):04X}>" for ch in text[:limit])


def check_text(text: str) -> None:
    """Refuse non-str, over-long and control, format, surrogate or separator characters.

    Space, tab, CR and LF are allowed here as separators (a query file ends in a newline); the
    tokenizer refuses them inside a string.
    """
    if not isinstance(text, str):
        fail("the query must be text")
    if len(text) > MAX_QUERY_CHARS:
        fail(f"the query is longer than {MAX_QUERY_CHARS} characters", MAX_QUERY_CHARS)
    for i, ch in enumerate(text):
        o = ord(ch)
        if o < 0x20:
            if ch not in _SEPARATORS:
                fail(f"control character U+{o:04X} at position {i}", i)
        elif o == 0x7F or (o > 0x7F and unicodedata.category(ch) in _FORBIDDEN):
            fail(f"control or invisible character U+{o:04X} at position {i}", i)


def tokenize(text: str) -> list[Token]:
    check_text(text)
    out: list[Token] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _SEPARATORS:
            i += 1
        elif ch in _ALPHA:
            j = i + 1
            while j < n and text[j] in _WORD_CHARS:
                j += 1
            if j - i > MAX_WORD:
                fail(f"a word is longer than {MAX_WORD} characters", i)
            out.append(Token("word", text[i:j].lower(), i))
            i = j
        elif ch == "'":
            i = _string(text, i, out)
        elif ch in _DIGITS or (ch == "-" and i + 1 < n and text[i + 1] in _DIGITS):
            i = _number(text, i, out)
        elif ch in "(),":
            out.append(Token(ch, ch, i))  # type: ignore[arg-type]
            i += 1
        elif ch == "=":
            out.append(Token("op", "=", i))
            i += 1
        elif ch == "!" and text[i + 1 : i + 2] == "=":
            out.append(Token("op", "!=", i))
            i += 2
        elif ch in "<>":
            two = text[i : i + 2]
            if two in ("<=", ">=", "<>"):
                out.append(Token("op", "!=" if two == "<>" else two, i))
                i += 2
            else:
                out.append(Token("op", ch, i))
                i += 1
        else:
            fail(f"unexpected character '{snippet(ch)}' at position {i}", i)
    out.append(Token("end", "", n))
    return out


def _string(text: str, start: int, out: list[Token]) -> int:
    n = len(text)
    parts: list[str] = []
    i = start + 1
    size = 0
    while True:
        if i >= n:
            fail(f"unterminated string starting at position {start}", start)
        ch = text[i]
        if ch == "'":
            if text[i + 1 : i + 2] == "'":
                parts.append("'")
                i += 2
                size += 1
            else:
                i += 1
                break
        else:
            if ch in _SEPARATORS and ch != " ":
                fail(f"a line break or tab inside a string at position {i}", i)
            parts.append(ch)
            i += 1
            size += 1
        if size > MAX_WORD:
            fail(f"a string is longer than {MAX_WORD} characters", start)
    out.append(Token("string", "".join(parts), start))
    return i


def _digits(text: str, i: int, cap: int, start: int) -> int:
    j = i
    while j < len(text) and text[j] in _DIGITS:
        j += 1
        if j - i > cap:
            fail(f"a number has more than {cap} digits", start)
    return j


def _number(text: str, start: int, out: list[Token]) -> int:
    n = len(text)
    i = start
    negative = text[i] == "-"
    if negative:
        i += 1
    j = _digits(text, i, MAX_DURATION_DIGITS if _is_duration(text, i) else MAX_NUMBER_DIGITS, start)
    if j < n and text[j] in _UNITS:
        return _duration(text, i, negative, start, out)
    if j + 1 < n and text[j] == "." and text[j + 1] in _DIGITS:
        k = _digits(text, j + 1, MAX_NUMBER_DIGITS, start)
        value = Decimal(text[start:k])
        end = k
    else:
        value = Decimal(text[start:j])
        end = j
    if end < n and (text[end] in _WORD_CHARS or text[end] == "."):
        fail(f"malformed number at position {start}", start)
    out.append(Token("number", value, start))
    return end


def _is_duration(text: str, i: int) -> bool:
    j = i
    while j < len(text) and text[j] in _DIGITS:
        j += 1
    return j < len(text) and text[j] in _UNITS


def _duration(text: str, i: int, negative: bool, start: int, out: list[Token]) -> int:
    n = len(text)
    last = -1
    total = timedelta(0)
    while True:
        j = _digits(text, i, MAX_DURATION_DIGITS, start)
        if j == i or j >= n or text[j] not in _UNITS:
            fail(f"malformed duration at position {start}", start)
        unit = _UNITS.index(text[j])
        if unit <= last:
            fail(
                "duration terms must be w, d, h, m, each at most once, in that order "
                f"(position {start})",
                start,
            )
        last = unit
        amount = int(text[i:j])
        total += (
            timedelta(weeks=amount),
            timedelta(days=amount),
            timedelta(hours=amount),
            timedelta(minutes=amount),
        )[unit]
        i = j + 1
        if i < n and text[i] in _DIGITS:
            continue
        break
    if i < n and (text[i] in _WORD_CHARS or text[i] == "."):
        fail(f"malformed duration at position {start}", start)
    out.append(Token("duration", -total if negative else total, start))
    return i
