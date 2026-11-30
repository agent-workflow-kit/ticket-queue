"""Identifier and duration grammars (docs/interface.md, Identifiers).

Every grammar is an explicit ASCII character class with a bounded repeat, matched with
``fullmatch`` after a length check, so a huge or hostile string is rejected in linear time and
nothing is folded (no case-insensitive or Unicode matching: ``\\d``, ``\\w`` and ``re.IGNORECASE``
would accept full-width digits, the Kelvin sign and the long s). A failure raises ``TqError``
``invalid_argument`` (exit 2); the message never echoes more than a short, sanitized prefix.

Each parser takes the raw string and returns it (a key upper-cased); they double as argparse
``type=`` functions through ``cli``. The actor grammar lives in ``identity`` (it also builds the
default actor).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from . import render
from .exitcodes import TqError

KEY_MAX = 128
SITE_MAX = 64
BOARD_MAX = 64
LABEL_KEY_MAX = 64
LABEL_VALUE_MAX = 256
HOLDER_MAX = 256
DECISION_ID_MAX = 128
LABEL_PAIRS_MAX = 16
LABELS_BYTES_MAX = 2048
CRON_INTERVALS = "1m 2m 3m 4m 5m 6m 10m 12m 15m 20m 30m 1h 2h 3h 4h 6h 8h 12h 24h".split()

_VALUE_CHARS = "A-Za-z0-9._:/#@+=,-"
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+")
_SITE = re.compile(rf"[A-Za-z0-9][A-Za-z0-9_-]{{0,{SITE_MAX - 1}}}")
_BOARD = re.compile(rf"[a-z][a-z0-9_-]{{0,{BOARD_MAX - 1}}}")
_LABEL_KEY = re.compile(rf"[a-z0-9][a-z0-9_.-]{{0,{LABEL_KEY_MAX - 1}}}")
_LABEL_VALUE = re.compile(rf"[{_VALUE_CHARS}]{{0,{LABEL_VALUE_MAX}}}")
_HOLDER = re.compile(rf"[{_VALUE_CHARS}]{{1,{HOLDER_MAX}}}")
_DECISION_ID = re.compile(rf"[A-Za-z0-9._:@/-]{{1,{DECISION_ID_MAX}}}")
_DURATION = re.compile(r"([0-9]{1,6})(ms|s|m|h|d|w)")

_UNIT_US = {"ms": 1000, "s": 10**6, "m": 60 * 10**6, "h": 3600 * 10**6}
MAX_DURATION = timedelta(seconds=3_153_600_000)  # 100 years; keeps now + duration in range
_UNIT_US |= {"d": 24 * 3600 * 10**6, "w": 7 * 24 * 3600 * 10**6}


def _fail(what: str, expected: str, raw: str, *, reason: str | None = None) -> TqError:
    shown = render.sanitize_line(raw, max_chars=40)
    return TqError("invalid_argument", f"{what} must be {expected}, got '{shown}'", reason=reason)


def _match(pattern: re.Pattern[str], maxlen: int, raw: str, what: str, expected: str) -> str:
    # The length check comes first so a megabyte of input never reaches the matcher.
    if not isinstance(raw, str) or len(raw) > maxlen or pattern.fullmatch(raw) is None:
        raise _fail(what, expected, raw if isinstance(raw, str) else "")
    return raw


def ticket_key(raw: str, what: str = "a ticket key") -> str:
    """``KEY`` (any letter case, at most 128 characters), returned upper-case."""
    expected = f"a key like PROJ-123 (letters, digits, _, a hyphen, a number; at most {KEY_MAX})"
    return _match(_KEY, KEY_MAX, raw, what, expected).upper()


def site_name(raw: str, what: str = "a site name") -> str:
    return _match(
        _SITE, SITE_MAX, raw, what, f"1 to {SITE_MAX} characters from A-Z a-z 0-9 _ - (not first)"
    )


def board_name(raw: str, what: str = "a board name") -> str:
    return _match(
        _BOARD,
        BOARD_MAX,
        raw,
        what,
        f"a lower-case name of 1 to {BOARD_MAX} characters (a-z 0-9 _ -)",
    )


def label_key(raw: str, what: str = "a label key") -> str:
    return _match(
        _LABEL_KEY, LABEL_KEY_MAX, raw, what, f"1 to {LABEL_KEY_MAX} characters from a-z 0-9 . _ -"
    )


def label_value(raw: str, what: str = "a label value") -> str:
    return _match(
        _LABEL_VALUE,
        LABEL_VALUE_MAX,
        raw,
        what,
        f"0 to {LABEL_VALUE_MAX} characters from A-Z a-z 0-9 . _ : / # @ + = , -",
    )


def holder(raw: str, what: str = "--holder") -> str:
    return _match(
        _HOLDER,
        HOLDER_MAX,
        raw,
        what,
        f"1 to {HOLDER_MAX} characters from A-Z a-z 0-9 . _ : / # @ + = , - (not empty)",
    )


def decision_id(raw: str, what: str = "--decision-id") -> str:
    return _match(
        _DECISION_ID,
        DECISION_ID_MAX,
        raw,
        what,
        f"1 to {DECISION_ID_MAX} characters from A-Z a-z 0-9 . _ : @ / -",
    )


def parse_label(raw: str, what: str = "--label") -> tuple[str, str]:
    """``k=v`` split at the first ``=``; returns ``(key, value)``."""
    # A value is at most 256 characters; the longest label is key + "=" + value.
    if len(raw) > LABEL_KEY_MAX + 1 + LABEL_VALUE_MAX:
        raise _fail(what, "key=value (key a-z 0-9 . _ -, value a short token)", raw)
    key, sep, value = raw.partition("=")
    if not sep:
        raise _fail(what, "key=value (key a-z 0-9 . _ -, value a short token)", raw)
    return label_key(key, f"the key of {what}"), label_value(value, f"the value of {what}")


def label(raw: str, what: str = "--label") -> str:
    parse_label(raw, what)
    return raw


def check_labels(labels: list[str]) -> None:
    """At most 16 pairs and 2 KiB of ``key=value`` text in total; else ``too_many_labels``."""
    total = sum(len(item) for item in labels)  # grammar-checked labels are ASCII
    if len(labels) > LABEL_PAIRS_MAX or total > LABELS_BYTES_MAX:
        raise TqError(
            "invalid_argument",
            f"a claim has at most {LABEL_PAIRS_MAX} labels and {LABELS_BYTES_MAX} bytes of labels",
            reason="too_many_labels",
        )


def parse_ticket_arg(raw: str, what: str = "a ticket") -> tuple[str | None, str]:
    """``KEY`` or ``<site>:KEY``; returns ``(site or None, upper-case key)``.

    A browse URL, a path or a second ``:`` fails one of the two grammars.
    """
    if not isinstance(raw, str) or len(raw) > SITE_MAX + 1 + KEY_MAX:
        raise _fail(what, "KEY or <site>:KEY", raw if isinstance(raw, str) else "")
    site, sep, key = raw.partition(":")
    if sep:
        return site_name(site, f"the site of {what}"), ticket_key(key, what)
    return None, ticket_key(raw, what)


def ticket_arg(raw: str, what: str = "a ticket") -> str:
    """The ticket argument normalized: the key upper-cased, the site kept as given."""
    site, key = parse_ticket_arg(raw, what)
    return key if site is None else f"{site}:{key}"


# --- durations ------------------------------------------------------------------------------------


def parse_duration(raw: str, what: str = "a duration") -> timedelta:
    """``<1 to 6 digits><ms|s|m|h|d|w>`` as a ``timedelta`` (zero is allowed here).

    More than 100 years (3153600000 s) is refused, so adding it to a date never overflows.
    """
    expected = "a number of up to 6 digits and a unit (ms, s, m, h, d, w), like 90m"
    if not isinstance(raw, str) or len(raw) > 8:
        raise _fail(what, expected, raw if isinstance(raw, str) else "")
    m = _DURATION.fullmatch(raw)
    if m is None:
        raise _fail(what, expected, raw)
    delta = timedelta(microseconds=int(m.group(1)) * _UNIT_US[m.group(2)])
    if delta > MAX_DURATION:
        raise _fail(what, "at most 100 years (3153600000s)", raw)
    return delta


def duration_flag(raw: str, what: str) -> str:
    """A flag duration (``--for``, ``--expires``): the grammar, and more than zero."""
    if not parse_duration(raw, what):
        raise _fail(what, "more than zero", raw)
    return raw


def interval_flag(raw: str, what: str) -> str:
    """``browse --interval``: the grammar only; zero is allowed (it turns the refresh off)."""
    parse_duration(raw, what)
    return raw


def ttl(raw: str, what: str = "--ttl") -> str:
    """``--ttl``: the grammar and at least one second (the maximum is ``claim.max_ttl``)."""
    if parse_duration(raw, what) < timedelta(seconds=1):
        raise _fail(what, "at least 1s", raw)
    return raw


def ttl_seconds(raw: str) -> int:
    """A validated ``--ttl`` in whole seconds, rounded up."""
    return -(-parse_duration(ttl(raw)) // timedelta(seconds=1))


def cron_interval(raw: str, what: str = "--interval") -> str:
    """One of ``CRON_INTERVALS``; anything else is ``invalid_interval``."""
    if raw in CRON_INTERVALS:
        return raw
    shown = render.sanitize_line(raw, max_chars=40)
    raise TqError(
        "invalid_argument",
        f"{what} must be one of {', '.join(CRON_INTERVALS)}, got '{shown}'",
        reason="invalid_interval",
    )


# --- instants -------------------------------------------------------------------------------------

_INSTANT = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,9}))?"
    r"(?:Z|([+-])([0-9]{2}):([0-9]{2}))"
)
INSTANT_MAX = 40


def instant(raw: str, what: str = "a time") -> datetime:
    """An RFC 3339 instant (``T`` and ``Z`` upper-case, an offset or ``Z`` required) as UTC.

    The result is whole seconds: a fraction rounds up, so a time is never earlier than asked. An
    unreadable, out-of-range or too long value exits 2 ``invalid_argument``.
    """
    expected = "an RFC 3339 time with an offset, like 2026-12-01T09:30:00Z"
    if not isinstance(raw, str) or len(raw) > INSTANT_MAX:
        raise _fail(what, expected, raw if isinstance(raw, str) else "")
    m = _INSTANT.fullmatch(raw)
    if m is None:
        raise _fail(what, expected, raw)
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    sign, off_h, off_m = m.group(8), m.group(9), m.group(10)
    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
        if m.group(7) is not None and m.group(7).strip("0"):
            moment += timedelta(seconds=1)
        if sign is not None:
            if int(off_h) > 23 or int(off_m) > 59:
                raise ValueError("offset")
            delta = timedelta(hours=int(off_h), minutes=int(off_m))
            moment = moment - delta if sign == "+" else moment + delta
    except (ValueError, OverflowError):
        raise _fail(what, expected, raw) from None
    return moment
