"""Sort keys: how each field kind sorts, and the stable multi-key sort of a list of tickets.

Per key a ticket gives a value or no value:

- TEXT: the first 512 characters, ASCII-lowercased, compared by code point;
- NUMBER: by value (int, float and Decimal mix; a NaN or infinite float has no value);
- DURATION: by value;
- BOOL: false before true (``None`` reads as false; ``mine`` and ``overdue`` are the conditions
  they stand for, so an unknown ``mine`` has no value).

A ticket with no value for a key (known absent or unknown) sorts last under both ASC and DESC.
After the user's keys the order ends on the caller's ``ident`` (site, key), always ascending, so
the result is a total order that does not depend on the input order.

Cost: each ticket's key values are read once; the sort is one stable pass per key, so
``O(keys * n log n)`` comparisons on values that are already cut to 512 characters.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import timedelta
from decimal import Decimal

from ..exitcodes import TqError
from .accessor import TicketFields
from .ast import ME, Cmp, OrderKey, Query
from .evaluator import Budget, _Eval
from .fields import FIELDS, Kind

DEFAULT_ORDER: tuple[OrderKey, ...] = (OrderKey("position"),)

_DERIVED = {
    "mine": Cmp("assignee", "=", ME),
    "overdue": Cmp("due", "<", timedelta(0)),
}


def order_by_allowed(query: Query) -> None:
    """For a caller that takes filters only (``next``): refuse a query that has an ORDER BY."""
    if query.order_by:
        raise TqError(
            "invalid_argument",
            "this command takes filters only; ORDER BY is not allowed",
            reason="order_by_not_allowed",
        )


def effective_order(query: Query) -> tuple[OrderKey, ...]:
    """The query's keys, or the named order ``position`` when it has none."""
    return query.order_by or DEFAULT_ORDER


def _value(ev: _Eval, key: OrderKey) -> object | None:
    """The sort value of one key for one ticket, or None when it has none."""
    name = key.field
    kind = FIELDS[name].kind
    if name in _DERIVED:
        tri = ev.run(_DERIVED[name])
        return None if tri is None else int(tri)
    if kind is Kind.BOOL:
        tri = ev.bool_field(name)
        return None if tri is None else int(tri)
    vals = ev.vals(name)
    if not vals:  # unknown (None) or known absent (empty)
        return None
    v = vals[0]
    assert isinstance(v, str | Decimal | timedelta)
    return v


def sort_tickets[T](
    items: Iterable[T],
    query: Query,
    *,
    fields: Callable[[T], TicketFields],
    ident: Callable[[T], tuple[str, str]],
) -> list[T]:
    """``items`` ordered by ``effective_order(query)`` then ``ident(item)`` = (site, key)."""
    rows = list(items)
    keys = effective_order(query)
    values: list[list[object | None]] = []
    for item in rows:
        ev = _Eval(fields(item), Budget())
        values.append([_value(ev, k) for k in keys])
    idents = [ident(item) for item in rows]
    order: Sequence[int] = sorted(range(len(rows)), key=idents.__getitem__)
    for pos in range(len(keys) - 1, -1, -1):
        desc = keys[pos].desc
        # A stable sort keeps equal rows in the previous pass's order, also with reverse=True.
        # The leading flag puts rows without a value last in either direction.
        order = sorted(
            order,
            key=lambda i, p=pos, d=desc: _sort_key(values[i][p], d),
            reverse=desc,
        )
    return [rows[i] for i in order]


def _sort_key(value: object | None, desc: bool) -> tuple[int, object]:
    if value is None:
        return (0 if desc else 1, 0)
    return (1 if desc else 0, value)
