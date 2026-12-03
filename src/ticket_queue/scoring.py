"""Signals, weights and the deterministic score (docs/interface.md, Scoring).

Pure functions of a stored ticket, one board's settings, the site's account id and an injected
aware ``now``: no clock read, no database, no I/O. Ordering of scored candidates is in
``ordering.py``; the query-engine adapter is in ``ticketfields.py``.

Arithmetic. Every term is an exact ``fractions.Fraction``. A config number becomes a Fraction
through ``Fraction(str(value))`` (so ``0.1`` is 1/10, not its binary value). The terms are summed
exactly and the total is rounded once, half up, to two decimals (``Score.total``, a ``Decimal``);
ordering compares the rounded totals. ``round_half_up`` is the one rounding routine (``--json``
rounds ``normalized`` and ``contribution`` to four places with it).

Unknown and none. A signal whose input is unknown (never read, named in ``incomplete``, or stored
with a shape ticketctl never produces) has ``state == "unknown"``, ``normalized is None`` and
contributes 0; a known absent optional value has ``state == "none"`` and contributes 0; otherwise
``state == "value"``. Nothing here raises on a stored value: the stored document is untrusted data.

Clamps (hostile stored or config values; a valid value is never changed):

- config numbers: a weight is clamped to 0..1000 and a unit value to 0..1; NaN, a bool and a
  non-number read as 0; ``priority_levels`` is clamped to 2..100 (a non-int reads as 5);
- ``age``: a ``created`` after today gives 0 (never negative); 90 days back or more gives 1;
- ``due``: any overdue date gives 1; ``estimate``: a negative one gives 1 and a huge one 0;
- ``priority`` fallback: a negative rank gives 1;
- the ``raw`` text of a term is cut to 256 characters and sanitized with ``render`` (at most 200
  output characters), so it can be printed as is.

A tombstone or degraded row has no readable content: every signal is unknown, except ``epic`` and
``labels`` (never unknown), which are 0 for the empty content. Its total is 0.00.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import islice
from typing import Any, Literal

from . import render
from .config_model import DEFAULT_PRIORITY_MAP, Board
from .model import StoredTicket

SIGNALS: tuple[str, ...] = (
    "priority",
    "sprint",
    "epic",
    "due",
    "assignee",
    "age",
    "labels",
    "size",
)

State = Literal["value", "none", "unknown"]

MAX_WEIGHT = 1000
AGE_FULL_DAYS = 90
DUE_FULL_DAYS = 3  # at or under: 1
DUE_ZERO_DAYS = 30  # at or over: 0
SIZE_SCALE = 13
MAX_ITEMS = 10_000  # a stored list longer than this reads as unknown (labels, sprints, fields)
_RAW_READ = 256  # characters of a ticket text read into a display value
_RAW_SHOWN = 200  # characters shown (markers count one)
_MAP_ENTRIES = 1024  # a config map is read up to this many entries (config caps it lower)

_ONE = Fraction(1)
_ZERO = Fraction(0)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def round_half_up(value: Fraction, places: int) -> Decimal:
    """``value`` rounded half up (toward +infinity on a tie) to ``places`` decimals, exactly."""
    scaled = value * 10**places
    n = (scaled + Fraction(1, 2)).__floor__()
    return Decimal(f"{n}e-{places}")


# -- settings ---------------------------------------------------------------------------------


def _number(value: object, lo: int, hi: int) -> Fraction:
    """A config number as a Fraction clamped to ``lo..hi``; a non-number or NaN reads as 0."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _ZERO
    if isinstance(value, float):
        if value != value:
            return _ZERO
        if value in (float("inf"), float("-inf")):
            return Fraction(hi if value > 0 else lo)
        out = Fraction(str(value))
    else:
        out = Fraction(value)
    return max(Fraction(lo), min(Fraction(hi), out))


@dataclass(frozen=True)
class ScoreSettings:
    """One board's scoring settings, converted once to exact numbers."""

    weights: dict[str, Fraction]
    priority_map: dict[str, Fraction]  # keys casefolded
    priority_levels: int
    sprint_active: Fraction
    sprint_future: Fraction
    label_bonus: dict[str, Fraction]
    prioritized_epics: tuple[str, ...]  # upper-cased, in priority order

    @classmethod
    def from_board(cls, board: Board) -> ScoreSettings:
        weights = {
            name: _number(getattr(board.weights, name, None), 0, MAX_WEIGHT) for name in SIGNALS
        }
        signals = board.signals
        pmap = {k.casefold(): _number(v, 0, 1) for k, v in DEFAULT_PRIORITY_MAP.items()}
        raw_map = signals.priority_map if isinstance(signals.priority_map, dict) else {}
        for name, value in islice(raw_map.items(), _MAP_ENTRIES):
            if isinstance(name, str):
                pmap[name.casefold()] = _number(value, 0, 1)
        levels = signals.priority_levels
        if isinstance(levels, bool) or not isinstance(levels, int):
            levels = 5
        elif not 2 <= levels <= 100:
            levels = max(2, min(100, levels))
        sprint = signals.sprint
        raw_bonus = signals.label_bonus if isinstance(signals.label_bonus, dict) else {}
        bonus = {
            name: _number(v, 0, 1)
            for name, v in islice(raw_bonus.items(), _MAP_ENTRIES)
            if isinstance(name, str)
        }
        epics = tuple(e.upper() for e in board.prioritized_epics if isinstance(e, str))
        return cls(
            weights=weights,
            priority_map=pmap,
            priority_levels=levels,
            sprint_active=_number(getattr(sprint, "active", 1), 0, 1),
            sprint_future=_number(getattr(sprint, "future", 0.3), 0, 1),
            label_bonus=bonus,
            prioritized_epics=epics,
        )

    @classmethod
    def default(cls) -> ScoreSettings:
        """The documented defaults (a ticket in no pool, ``why`` of an unowned ticket)."""
        return cls.from_board(_default_board())


def _default_board() -> Board:
    return Board.model_validate({"source": {"projects": ["X"]}})


# -- results ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Term:
    signal: str
    state: State
    raw: str | None  # the input, sanitized and bounded for display; None when there is none
    weight: Fraction
    normalized: Fraction | None  # 0..1; None when unknown
    contribution: Fraction  # weight * normalized; 0 when unknown or none


@dataclass(frozen=True)
class Score:
    terms: tuple[Term, ...]  # in ``SIGNALS`` order
    exact: Fraction  # the exact sum of the contributions
    total: Decimal  # ``exact`` rounded half up to two decimals


class LazyScore(Score):
    """A ``Score`` computed on first use: for a ticket whose score nothing may ever read.

    The three fields are properties over one call of ``compute`` (made at most once), so a reader
    sees exactly the ``Score`` that ``score_ticket`` returns; a view that never reads it (the
    counts of ``boards``, the head of the order) never pays for it. Not thread-safe in the sense
    that two first reads may both compute, which gives the same value.
    """

    _compute: Callable[[], Score]
    _score: Score | None

    def __init__(self, compute: Callable[[], Score]) -> None:
        object.__setattr__(self, "_compute", compute)
        object.__setattr__(self, "_score", None)

    def _get(self) -> Score:
        score = self._score
        if score is None:
            score = self._compute()
            object.__setattr__(self, "_score", score)
        return score

    @property
    def terms(self) -> tuple[Term, ...]:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._get().terms

    @property
    def exact(self) -> Fraction:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._get().exact

    @property
    def total(self) -> Decimal:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._get().total

    def __eq__(self, other: object) -> bool:
        """Equal to any ``Score`` of the same value, eager or lazy (as the dataclass eq would be
        for two eager ones); the reflected comparison of an eager ``Score`` reaches this too, a
        subclass being tried first."""
        if not isinstance(other, Score):
            return NotImplemented
        return (self.terms, self.exact, self.total) == (other.terms, other.exact, other.total)

    def __hash__(self) -> int:
        return hash((self.terms, self.exact, self.total))


# -- reading the stored fields ----------------------------------------------------------------


class FieldsView:
    """A stored ticket's fields as the signals read them (wrong shapes read as unknown)."""

    def __init__(self, ticket: StoredTicket) -> None:
        unreadable = ticket.tombstone or ticket.degraded or not isinstance(ticket.fields, dict)
        self.fields: Mapping[str, Any] = {} if unreadable else ticket.fields
        inc = self.fields.get("incomplete")
        self.all_unknown = inc is not None and not isinstance(inc, list)
        self.incomplete: frozenset[str] = (
            frozenset(x for x in inc if isinstance(x, str))
            if isinstance(inc, list)
            else frozenset()
        )

    def known(self, name: str) -> bool:
        return not self.all_unknown and name in self.fields and name not in self.incomplete

    def get(self, name: str) -> Any:
        return self.fields.get(name)


def _display(value: object) -> str:
    if isinstance(value, str):
        text = value
    elif value is None or isinstance(value, bool | float):
        text = repr(value)
    elif isinstance(value, int):
        text = repr(value) if value.bit_length() <= 64 else "<int>"
    else:
        text = f"<{type(value).__name__}>"
    return render.sanitize_line(text[:_RAW_READ], max_chars=_RAW_SHOWN)


def _term(
    signal: str, st: ScoreSettings, state: State, norm: Fraction | None, raw: str | None
) -> Term:
    weight = st.weights[signal]
    contribution = weight * norm if norm is not None else _ZERO
    return Term(signal, state, raw, weight, norm, contribution)


def _unknown(signal: str, st: ScoreSettings, raw: str | None = None) -> Term:
    return _term(signal, st, "unknown", None, raw)


def _none(signal: str, st: ScoreSettings, raw: str | None = None) -> Term:
    return _term(signal, st, "none", _ZERO, raw)


def _value(signal: str, st: ScoreSettings, norm: Fraction, raw: str | None) -> Term:
    return _term(signal, st, "value", max(_ZERO, min(_ONE, norm)), raw)


def _priority(f: FieldsView, st: ScoreSettings) -> Term:
    if not f.known("priority"):
        return _unknown("priority", st)
    p = f.get("priority")
    if p is None:
        return _none("priority", st)
    name = p.get("name") if isinstance(p, dict) else None
    if not isinstance(name, str):
        return _unknown("priority", st)
    shown = _display(name)
    mapped = st.priority_map.get(name[:_RAW_READ].casefold()) if len(name) <= _RAW_READ else None
    if mapped is not None:
        return _value("priority", st, mapped, shown)
    rank = p.get("rank")
    if isinstance(rank, bool) or not isinstance(rank, int):
        return _unknown("priority", st, shown)
    return _value("priority", st, 1 - Fraction(rank, st.priority_levels - 1), shown)


def _sprint(f: FieldsView, st: ScoreSettings) -> Term:
    sprints = f.get("sprints")
    if not f.known("sprints") or not isinstance(sprints, list):
        return _unknown("sprint", st)
    if len(sprints) > MAX_ITEMS:
        return _unknown("sprint", st)
    if not sprints:
        return _none("sprint", st)
    states = [s["state"] for s in sprints if isinstance(s, dict) and "state" in s]
    if not any(isinstance(x, str) for x in states):
        return _unknown("sprint", st)
    if any(x == "active" for x in states):
        return _value("sprint", st, st.sprint_active, "active")
    if any(x == "future" for x in states):
        return _value("sprint", st, st.sprint_future, "future")
    return _value("sprint", st, _ZERO, None)


def _link_key(f: FieldsView, name: str) -> str | None:
    link = f.get(name)
    key = link.get("key") if isinstance(link, dict) else None
    return key[:_RAW_READ].upper() if isinstance(key, str) else None


def _epic(f: FieldsView, st: ScoreSettings) -> Term:
    n = len(st.prioritized_epics)
    best = _ZERO
    shown: str | None = None
    for name in ("epic", "parent"):
        key = _link_key(f, name)
        if key is None or key not in st.prioritized_epics:
            continue
        value = _ONE - Fraction(st.prioritized_epics.index(key), n)
        if shown is None or value > best:
            best, shown = value, _display(key)
    return _value("epic", st, best, shown)


def parse_date(text: object) -> date | None:
    if not isinstance(text, str) or not _DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _due(f: FieldsView, st: ScoreSettings, today: date) -> Term:
    if not f.known("due_date"):
        return _unknown("due", st)
    raw = f.get("due_date")
    if raw is None:
        return _none("due", st)
    due = parse_date(raw)
    if due is None:
        return _unknown("due", st, _display(raw))
    d = (due - today).days
    if d <= DUE_FULL_DAYS:
        norm = _ONE
    elif d >= DUE_ZERO_DAYS:
        norm = _ZERO
    else:
        norm = Fraction(DUE_ZERO_DAYS - d, DUE_ZERO_DAYS - DUE_FULL_DAYS)
    return _value("due", st, norm, _display(raw))


def _assignee(f: FieldsView, st: ScoreSettings, account_id: str | None) -> Term:
    if not account_id or not f.known("assignee"):
        return _unknown("assignee", st)
    who = f.get("assignee")
    if who is None:
        return _value("assignee", st, _ZERO, "unassigned")
    if not isinstance(who, dict):
        return _unknown("assignee", st)
    theirs = who.get("account_id")
    mine = isinstance(theirs, str) and theirs == account_id
    return _value("assignee", st, _ONE if mine else _ZERO, "me" if mine else "other")


def parse_ts(raw: object) -> datetime | None:
    """A strict ``YYYY-MM-DDTHH:MM:SSZ`` timestamp as an aware UTC datetime, else None."""
    if not isinstance(raw, str) or not _TS.fullmatch(raw):
        return None
    try:  # the same fields strptime reads (the pattern above is digits only); ~10x cheaper
        return datetime(
            int(raw[0:4]),
            int(raw[5:7]),
            int(raw[8:10]),
            int(raw[11:13]),
            int(raw[14:16]),
            int(raw[17:19]),
            tzinfo=UTC,
        )
    except ValueError:
        return None


def _created_date(raw: object) -> date | None:
    moment = parse_ts(raw)
    return None if moment is None else moment.date()


def _age(f: FieldsView, st: ScoreSettings, today: date) -> Term:
    if not f.known("created"):
        return _unknown("age", st)
    raw = f.get("created")
    created = _created_date(raw)
    if created is None:
        return _unknown("age", st, None if raw is None else _display(raw))
    days = max(0, (today - created).days)
    return _value("age", st, Fraction(min(days, AGE_FULL_DAYS), AGE_FULL_DAYS), _display(raw))


def _labels(f: FieldsView, st: ScoreSettings) -> Term:
    labels = f.get("labels")
    total = _ZERO
    hits: list[str] = []
    if isinstance(labels, list) and len(labels) > MAX_ITEMS:
        return _unknown("labels", st)
    if isinstance(labels, list) and st.label_bonus:
        for label in sorted({x for x in labels if isinstance(x, str)}):
            bonus = st.label_bonus.get(label)
            if bonus is not None:
                total += bonus
                hits.append(label)
    return _value("labels", st, total, _display(",".join(hits)) if hits else None)


def estimate_of(f: FieldsView) -> Fraction | None:
    """The stored estimate as an exact number, or None when unknown, null or not finite."""
    if not f.known("estimate"):
        return None
    v = f.get("estimate")
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return None
        return Fraction(repr(v))
    return Fraction(v)


def _size(f: FieldsView, st: ScoreSettings) -> Term:
    est = estimate_of(f)
    if est is None:
        return _unknown("size", st)
    return _value("size", st, _ONE - est / SIZE_SCALE, _display(f.get("estimate")))


def score_ticket(
    ticket: StoredTicket, settings: ScoreSettings, *, account_id: str | None, now: datetime
) -> Score:
    """The deterministic score of ``ticket`` under its owner board's ``settings`` at ``now``.

    ``account_id`` is the stored account of the ticket's site (None when unknown); ``now`` must be
    timezone-aware (ValueError), and its UTC date is "today".
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    today = now.astimezone(UTC).date()
    f = FieldsView(ticket)
    terms = (
        _priority(f, settings),
        _sprint(f, settings),
        _epic(f, settings),
        _due(f, settings, today),
        _assignee(f, settings, account_id),
        _age(f, settings, today),
        _labels(f, settings),
        _size(f, settings),
    )
    exact = sum((t.contribution for t in terms), _ZERO)
    return Score(terms, exact, round_half_up(exact, 2))
