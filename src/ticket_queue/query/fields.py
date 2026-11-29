"""The field table: every name a query may use, its type and whether ORDER BY accepts it.

Docs: interface.md, Query language. The evaluator and the parser read this table only; the value
of a field for one ticket comes from the ``TicketFields`` accessor (``accessor.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Kind(Enum):
    TEXT = "text"  # one string, or (``multi``) a collection of strings of which any may match
    SET = "set"  # a collection of strings: ``labels``, ``claim_label``
    FREE_TEXT = "free_text"  # ``text``: LIKE only, over title, key and labels
    NUMBER = "number"
    DURATION = "duration"
    BOOL = "bool"


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    kind: Kind
    multi: bool = False  # a TEXT field whose accessor value is a collection (``sprint``)
    orderable: bool = True  # False for the fields ORDER BY refuses (issue #15)
    derived: bool = (
        False  # ``mine`` and ``overdue``: rewritten by the parser, never asked of the accessor
    )


def _text(*names: str) -> list[Field]:
    return [Field(n, Kind.TEXT) for n in names]


_FIELDS: list[Field] = [
    *_text(
        "key",
        "project",
        "title",
        "status",
        "category",
        "type",
        "priority",
        "assignee",
        "reporter",
        "epic",
        "parent",
        "board",
        "holder",
    ),  # fmt: skip
    # todo(#15): decide how a multi-valued sprint sorts (or set orderable False)
    Field("sprint", Kind.TEXT, multi=True),
    Field("labels", Kind.SET, orderable=False),
    Field("claim_label", Kind.SET, orderable=False),
    Field("text", Kind.FREE_TEXT, orderable=False),
    *[
        Field(n, Kind.NUMBER)
        for n in ("estimate", "score", "position", "rerank_position", "failures")
    ],
    *[Field(n, Kind.DURATION) for n in ("age", "updated", "due")],
    *[
        Field(n, Kind.BOOL)
        for n in ("pointed", "blocked", "claimed", "pinned", "skipped", "eligible")
    ],
    Field("mine", Kind.BOOL, derived=True),
    Field("overdue", Kind.BOOL, derived=True),
]

FIELDS: dict[str, Field] = {f.name: f for f in _FIELDS}

# Fields that accept the unquoted word ``me``.
PERSON_FIELDS = frozenset({"assignee", "reporter"})

# What the free-text field ``text`` is evaluated over.
TEXT_FIELD_SOURCES = ("title", "key", "labels")
