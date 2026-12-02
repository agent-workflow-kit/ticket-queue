"""One list row as the TUI shows it, and the header sort (no Textual).

A ``Row`` holds raw values taken from the same accessor the query language reads
(``listquery.accessor``), so the list, ``list`` and a query always agree. Nothing here is printed:
``columns.cell_text`` turns a value into text and ``cells.fit`` makes that text safe. A value is
``UNKNOWN`` (not loaded, named in ``incomplete``, a tombstone-like row), ``None`` (known absent)
or the value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .. import listquery
from ..ordering import Ranked
from ..query import UNKNOWN, ident_key
from ..query.ast import ascii_lower
from ..readview import View

# The value columns of a row (``note`` is not a value: it comes from the board and the view).
VALUE_COLUMNS = ("key", "score", "pos", "title", "status", "pri", "est", "sprint", "age")
_TEXT = frozenset({"title", "status", "pri", "sprint"})
_COMPARED_CHARS = 512


@dataclass(slots=True)
class Row:
    site: str
    key: str
    board: str | None
    eligible: bool
    position: int | None
    values: dict[str, Any]
    flags: str
    reasons: tuple[str, ...] = ()
    updated: object = None  # the stored ``updated`` value, for the ``[changed]`` marker
    stale_code: str | None = None  # the board's failure code while its last refresh failed
    # What the user saw, for the actions (a key acts on this, never on a re-guess of the store).
    pinned: bool = False
    skipped: bool = False
    claimed: bool = False
    holder: str | None = None  # the live claim's holder (None: no claim, or a holderless one)
    ident: tuple[str, str, int, str] = field(init=False)

    def __post_init__(self) -> None:
        self.ident = ident_key((self.site, self.key))

    @property
    def ref(self) -> str:
        return f"{self.site}:{self.key}"


def _flags(view: View, r: Ranked) -> str:
    c = r.candidate
    j = view.of(r)
    out: list[str] = []
    if c.pin_index is not None and c.board is not None:
        out.append("P")
    if j.claim is not None:
        out.append(f"C:{j.claim.holder}" if j.claim.holder else "C")
    if j.skip is not None:
        out.append("S")
    found = view.rerank_ref(r)
    if found is not None and found[0].applied:
        out.append("R")
    if c.eligibility.overridden or c.eligibility.pinned_blocked or c.ticket.degraded:
        out.append("!")
    return "".join(out) if len(out) < 2 else " ".join(out)


def make_row(view: View, r: Ranked, stale_codes: dict[str, str]) -> Row:
    """The row of one ranked ticket of ``view``."""
    t = r.candidate.ticket
    fields = listquery.accessor(view, r)
    sprint = fields.get("sprint")
    values: dict[str, Any] = {
        "key": t.key,
        "score": fields.get("score") if r.candidate.board is not None else None,
        "pos": r.position,
        "title": fields.get("title"),
        "status": fields.get("status"),
        "pri": fields.get("priority"),
        "est": fields.get("estimate"),
        "sprint": sprint if sprint in (None, UNKNOWN) else ", ".join(sorted(sprint)),  # type: ignore[arg-type]
        "age": fields.get("age"),
    }
    reasons: tuple[str, ...] = ()
    if not r.candidate.eligibility.eligible:
        from ..rules import RULES  # the verdict names, in the order ``list --all`` prints them

        v = r.candidate.eligibility.verdicts
        over = r.candidate.eligibility.overridden
        reasons = tuple(
            str(v[rule].reason) for rule in RULES if v[rule].result != "pass" and rule not in over
        )
    joined = view.of(r)
    raw = t.fields.get("updated") if isinstance(t.fields, dict) else None
    board = r.candidate.board
    return Row(
        site=t.site,
        key=t.key,
        board=board,
        eligible=r.candidate.eligibility.eligible,
        position=r.position,
        values=values,
        flags=_flags(view, r),
        reasons=reasons,
        updated=raw,
        stale_code=None if board is None else stale_codes.get(board),
        pinned=r.candidate.pin_index is not None,
        skipped=joined.skip is not None,
        claimed=joined.claim is not None,
        holder=None if joined.claim is None else joined.claim.holder,
    )


def sort_value(row: Row, column: str) -> Any | None:
    """The parsed value a header sort compares (None: unknown or absent, sorted last)."""
    if column == "flags":
        return row.flags
    if column == "key":
        return row.ident
    value = row.values.get(column)
    if value is None or value is UNKNOWN:
        return None
    if column in _TEXT:
        return ascii_lower(str(value)[:_COMPARED_CHARS])
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    return value


def sort_rows(rows: list[Row], column: str, *, desc: bool) -> list[Row]:
    """``rows`` by the parsed value of ``column``; unknown last in both directions; ties by id."""
    base = sorted(rows, key=lambda r: r.ident)
    keyed = [(v, r) for r in base if (v := sort_value(r, column)) is not None]
    rest = [r for r in base if sort_value(r, column) is None]
    keyed.sort(key=lambda p: p[0], reverse=desc)
    return [r for _, r in keyed] + rest
