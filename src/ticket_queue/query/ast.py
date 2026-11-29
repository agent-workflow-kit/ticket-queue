"""The query AST. Nodes are frozen and hold only parsed data, never query text.

``Query.order_by`` holds the ORDER BY keys (empty when the text has none).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Literal


class _Me:
    """The unquoted word ``me`` (a singleton)."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "ME"


ME = _Me()

Value = str | Decimal | timedelta | bool | _Me
Op = Literal["=", "!=", "<", "<=", ">", ">="]
# One compiled LIKE element: a literal (already ASCII-lowercased), ``_`` or ``%``.
LikeToken = tuple[Literal["lit", "one", "many"], str]


@dataclass(frozen=True, slots=True)
class Cmp:
    field: str
    op: Op
    value: Value


@dataclass(frozen=True, slots=True)
class In:
    field: str
    values: tuple[Value, ...]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class IsNull:
    field: str
    negated: bool = False


@dataclass(frozen=True, slots=True)
class Like:
    field: str
    pattern: str  # the source pattern, for display
    tokens: tuple[LikeToken, ...]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class BoolField:
    field: str


@dataclass(frozen=True, slots=True)
class Not:
    item: Node


@dataclass(frozen=True, slots=True)
class And:
    items: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class Or:
    items: tuple[Node, ...]


Node = Cmp | In | IsNull | Like | BoolField | Not | And | Or


@dataclass(frozen=True, slots=True)
class OrderKey:
    field: str
    desc: bool = False


@dataclass(frozen=True, slots=True)
class Query:
    # ``where`` None: no filter (matches every ticket). ``order_by`` empty: the named order
    # ``position`` (``effective_order``); it stays empty so a caller can tell that the text had no
    # ORDER BY (``order_by_allowed``).
    where: Node | None
    order_by: tuple[OrderKey, ...] = ()


def join(first: Query, second: Query) -> Query:
    """Both filters must hold (a side without one is dropped); the ORDER BY of ``second`` wins
    when it has one, else ``first``'s stays. For a default query joined with a user query."""
    if first.where is None:
        where = second.where
    elif second.where is None:
        where = first.where
    else:
        where = And((first.where, second.where))
    return Query(where, second.order_by or first.order_by)


_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_lower(text: str) -> str:
    """Fold ASCII letters only (the Kelvin sign, dotted I and the like stay as they are)."""
    return text.translate(_LOWER)


def compile_like(pattern: str) -> tuple[LikeToken, ...]:
    """Compile a LIKE pattern (``%``, ``_``, ``\\`` escape) to tokens; ValueError when malformed."""
    out: list[LikeToken] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n or pattern[i + 1] not in "%_\\":
                raise ValueError("a backslash in a LIKE pattern must escape %, _ or a backslash")
            out.append(("lit", pattern[i + 1]))
            i += 2
            continue
        if ch == "%":
            out.append(("many", "%"))
        elif ch == "_":
            out.append(("one", "_"))
        else:
            out.append(("lit", ascii_lower(ch)))
        i += 1
    return tuple(out)
