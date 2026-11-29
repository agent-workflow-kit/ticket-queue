"""Kleene three-valued evaluation of a parsed query over one ticket (``TicketFields``).

Results are ``True``, ``False`` or ``None`` (unknown). A row is kept only when the whole
expression is ``True``. Evaluation is plain Python over the accessor: no query text is ever
interpreted, and the only unbounded-looking work, ``LIKE``, is an iterative matcher that counts
every step against a per-row budget (``LIKE_BUDGET``, then ``too_expensive``).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from functools import lru_cache

from ..exitcodes import TqError
from .accessor import UNKNOWN, TicketFields
from .ast import (
    ME,
    And,
    BoolField,
    Cmp,
    In,
    IsNull,
    Like,
    LikeToken,
    Node,
    Not,
    Or,
    Query,
    Value,
    ascii_lower,
)
from .fields import FIELDS, TEXT_FIELD_SOURCES, Kind

LIKE_BUDGET = 100_000  # character comparisons per row, summed over its LIKE conditions
COMPARED_CHARS = 512  # only the first 512 characters of a text are compared

Tri = bool | None


class Budget:
    """Counts LIKE comparison steps for one row; ``used`` never exceeds ``limit``."""

    def __init__(self, limit: int = LIKE_BUDGET) -> None:
        self.limit = limit
        self.used = 0

    def spend(self, n: int = 1) -> None:
        if self.used + n > self.limit:
            raise TqError(
                "invalid_argument",
                "the query is too expensive to evaluate "
                f"(over {self.limit} comparisons for one ticket)",
                reason="too_expensive",
            )
        self.used += n


def like_match(text: str, tokens: tuple[LikeToken, ...], budget: Budget) -> bool:
    """Whole-string match of ``text`` (already ASCII-lowercased) against compiled tokens.

    Iterative, with backtracking only to the last ``%``; each loop step is one comparison.
    """
    text = text[:COMPARED_CHARS]
    n, m = len(text), len(tokens)
    i = j = 0
    star = -1
    mark = 0
    while i < n:
        budget.spend()
        if j < m and tokens[j][0] == "many":
            star = j
            mark = i
            j += 1
        elif j < m and (tokens[j][0] == "one" or tokens[j][1] == text[i]):
            i += 1
            j += 1
        elif star >= 0:
            j = star + 1
            mark += 1
            i = mark
        else:
            return False
    while j < m and tokens[j][0] == "many":
        j += 1
    return j == m


def evaluate(query: Query | Node, ticket: TicketFields, budget: Budget | None = None) -> Tri:
    """The three-valued result for one ticket; a fresh budget per call unless one is given."""
    node = query.where if isinstance(query, Query) else query
    if node is None:
        return True
    return _Eval(ticket, budget or Budget()).run(node)


def matches(query: Query | Node, ticket: TicketFields, budget: Budget | None = None) -> bool:
    """True only when the query is true (unknown and false are both dropped)."""
    return evaluate(query, ticket, budget) is True


def _not(v: Tri) -> Tri:
    return None if v is None else not v


# What a field holds for one ticket: UNKNOWN, or the tuple of its present values (empty = absent).
_Vals = tuple[object, ...] | None  # None stands for UNKNOWN


class _Eval:
    def __init__(self, ticket: TicketFields, budget: Budget) -> None:
        self.t = ticket
        self.budget = budget

    def run(self, node: Node) -> Tri:
        if isinstance(node, And):
            result: Tri = True
            for item in node.items:
                v = self.run(item)
                if v is False:
                    return False
                if v is None:
                    result = None
            return result
        if isinstance(node, Or):
            result = False
            for item in node.items:
                v = self.run(item)
                if v is True:
                    return True
                if v is None:
                    result = None
            return result
        if isinstance(node, Not):
            return _not(self.run(node.item))
        if isinstance(node, BoolField):
            return self.bool_field(node.field)
        if isinstance(node, Cmp):
            return self.cmp(node)
        if isinstance(node, In):
            r = self.in_list(node)
            return _not(r) if node.negated else r
        if isinstance(node, IsNull):
            if FIELDS[node.field].kind is Kind.BOOL:
                null = self.bool_is_null(node.field)
                return not null if node.negated else null
            vals = self.vals(node.field)
            null = vals is None or len(vals) == 0
            return not null if node.negated else null
        return self.like(node)

    # -- value access --
    def bool_field(self, name: str) -> Tri:
        v = self.t.get(name)
        if v is UNKNOWN:
            return None
        if v is None:
            return False
        if not isinstance(v, bool):
            raise TypeError(f"field {name!r} must be bool, got {type(v).__name__}")
        return v

    def bool_is_null(self, name: str) -> bool:
        """A BOOL is null only when unknown; ``None`` and either bool are known values."""
        v = self.t.get(name)
        if v is UNKNOWN:
            return True
        if v is not None and not isinstance(v, bool):
            raise TypeError(f"field {name!r} must be bool, got {type(v).__name__}")
        return False

    def vals(self, name: str) -> _Vals:
        """Normalized present values: lowered text (first 512 chars), Decimals, timedeltas."""
        spec = FIELDS[name]
        v = self.t.get(name)
        if v is UNKNOWN:
            return None
        kind = spec.kind
        if kind is Kind.SET or (kind is Kind.TEXT and spec.multi):
            if isinstance(v, str | bytes) or not isinstance(v, set | frozenset | tuple | list):
                raise TypeError(f"field {name!r} must be a collection of text")
            return tuple(_text(x, name) for x in v)
        if v is None:
            return ()
        if kind is Kind.TEXT:
            return (_text(v, name),)
        if kind is Kind.NUMBER:
            if isinstance(v, bool) or not isinstance(v, int | float | Decimal):
                raise TypeError(f"field {name!r} must be a number")
            if isinstance(v, float):
                if math.isnan(v) or math.isinf(v):
                    return None
                return (Decimal(repr(v)),)
            if isinstance(v, Decimal) and not v.is_finite():
                return None
            return (Decimal(v),)
        if kind is Kind.DURATION:
            if not isinstance(v, timedelta):
                raise TypeError(f"field {name!r} must be a timedelta")
            return (v,)
        raise TypeError(f"field {name!r} cannot be read as a value")

    # -- conditions --
    def eq(self, name: str, vals: _Vals, lit: Value) -> Tri:
        if lit is ME:
            return self.t.is_me(name)
        if vals is None:
            return None
        if isinstance(lit, str):
            lit = _fold(lit)
        return any(v == lit for v in vals)

    def cmp(self, node: Cmp) -> Tri:
        if node.op == "!=":
            return _not(self.cmp(Cmp(node.field, "=", node.value)))
        if node.op == "=":
            vals = None if node.value is ME else self.vals(node.field)
            return self.eq(node.field, vals, node.value)
        vals = self.vals(node.field)
        if vals is None:
            return None
        if not vals:
            return False
        left, right = vals[0], node.value
        return _RELATIONAL[node.op](left, right)  # type: ignore[operator]

    def in_list(self, node: In) -> Tri:
        vals = None if all(v is ME for v in node.values) else self.vals(node.field)
        result: Tri = False
        for lit in node.values:
            r = self.eq(node.field, vals, lit)
            if r is True:
                return True
            if r is None:
                result = None
        return result

    def like(self, node: Like) -> Tri:
        names = TEXT_FIELD_SOURCES if node.field == "text" else (node.field,)
        unknown = False
        found = False
        for name in names:
            vals = self.vals(name)
            if vals is None:
                unknown = True
                continue
            for v in vals:
                assert isinstance(v, str)
                if like_match(v, node.tokens, self.budget):
                    found = True
                    break
            if found:
                break
        result: Tri = True if found else (None if unknown else False)
        return _not(result) if node.negated else result


@lru_cache(maxsize=4096)
def _fold(lit: str) -> str:
    """A query literal lowered and cut once, not once per row."""
    return ascii_lower(lit)[:COMPARED_CHARS]


def _text(v: object, name: str) -> str:
    if not isinstance(v, str):
        raise TypeError(f"field {name!r} must be text, got {type(v).__name__}")
    return ascii_lower(v[:COMPARED_CHARS])


_RELATIONAL: dict[str, Callable[[object, object], bool]] = {
    "<": lambda a, b: a < b,  # type: ignore[operator]
    "<=": lambda a, b: a <= b,  # type: ignore[operator]
    ">": lambda a, b: a > b,  # type: ignore[operator]
    ">=": lambda a, b: a >= b,  # type: ignore[operator]
}
