"""The query AST. Nodes are frozen and hold only parsed data, never query text.

Issue #15 (ORDER BY) extends ``Query.order_by``; the ``where`` tree does not change.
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
class Query:
    # None: no filter (matches every ticket). A caller that joins two queries must drop a side whose
    # ``where`` is None before ``And((a, b))``, and take ``order_by`` from one side only.
    # TODO(#15): define the join together with ORDER BY.
    where: Node | None
    order_by: tuple[()] = ()  # TODO(#15): the ORDER BY keys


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
