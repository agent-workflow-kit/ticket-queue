"""Query language: grammar, parser, evaluator and field table (UI-free; Stage 1).

``parse(text)`` returns a ``Query``; ``evaluate``/``matches`` run it over anything that satisfies
the ``TicketFields`` accessor protocol (``accessor.py``). ORDER BY and sort keys are issue #15.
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
    Query,
)
from .evaluator import LIKE_BUDGET, Budget, evaluate, like_match, matches
from .fields import FIELDS, Field, Kind
from .lexer import MAX_QUERY_CHARS, check_text
from .parser import parse

__all__ = [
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
    "Query",
    "TicketFields",
    "Unknown",
    "check_text",
    "evaluate",
    "like_match",
    "matches",
    "parse",
]
