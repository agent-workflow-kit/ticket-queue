"""Query language: grammar, parser, evaluator and field table (UI-free; Stage 1).

``parse(text)`` returns a ``Query``; ``evaluate``/``matches`` run it over anything that satisfies
the ``TicketFields`` accessor protocol (``accessor.py``).
``sort_tickets`` orders tickets by the query's ORDER BY keys (``sort.py``).
"""

from .accessor import UNKNOWN, TicketFields, Unknown
from .ast import (
    ME,
    And,
    BoolField,
    Cmp,
    In,
    IsNull,
    Like,
    Node,
    Not,
    Or,
    OrderKey,
    Query,
    join,
)
from .evaluator import LIKE_BUDGET, Budget, evaluate, like_match, matches
from .fields import FIELDS, Field, Kind
from .lexer import MAX_QUERY_CHARS, check_text
from .parser import parse
from .sort import DEFAULT_ORDER, effective_order, ident_key, order_by_allowed, sort_tickets

__all__ = [
    "DEFAULT_ORDER",
    "FIELDS",
    "LIKE_BUDGET",
    "MAX_QUERY_CHARS",
    "ME",
    "UNKNOWN",
    "And",
    "BoolField",
    "Budget",
    "Cmp",
    "Field",
    "In",
    "IsNull",
    "Kind",
    "Like",
    "Node",
    "Not",
    "Or",
    "OrderKey",
    "Query",
    "TicketFields",
    "Unknown",
    "check_text",
    "effective_order",
    "evaluate",
    "ident_key",
    "join",
    "like_match",
    "matches",
    "order_by_allowed",
    "parse",
    "sort_tickets",
]
