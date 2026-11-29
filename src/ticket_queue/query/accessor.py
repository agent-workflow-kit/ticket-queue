"""The ticket-field accessor: how the evaluator reads one ticket, without knowing the store.

``get(field)`` returns, by the field's kind (``fields.py``):

- TEXT: ``str`` (``assignee`` is the display name), ``None`` for a known absent value;
- multi-valued TEXT (``sprint``) and SET (``labels``, ``claim_label``): a ``set``, ``frozenset``,
  ``tuple`` or ``list`` of ``str``; empty means known absent;
- NUMBER: ``int``, ``float`` or ``Decimal`` (never ``bool``), ``None`` when known absent. A NaN or
  infinite float counts as unknown;
- DURATION: ``datetime.timedelta`` (``due`` is the whole days to the due date, negative when
  overdue), ``None`` when known absent;
- BOOL: ``bool``; ``None`` is a known value that reads as false (``IS NULL`` is false on it; a BOOL
  is null only when ``UNKNOWN``).

Any field may instead return ``UNKNOWN`` (named in ``incomplete``, or not loaded). ``mine`` and
``overdue`` are never asked for: the parser rewrites them to ``assignee = me`` and ``due < 0d``.
``position`` is ``None`` for an ineligible ticket.

``is_me(field)`` answers ``field = me`` for ``assignee`` or ``reporter``: True when the ticket's
person is the account id of the ticket's own site, False when it is someone else or absent,
``None`` (unknown) when the site has no stored account or the field is unknown.

Adapter duties:

- A tombstone or degraded row returns ``UNKNOWN`` for every content field, never ``None``; its
  ``key``, ``project`` and the facts joined from the store stay known. So does every field named in
  the ticket's ``incomplete`` set.
- The adapter closes over one per-run ``now`` and ``today`` for the duration fields, so every row of
  one command is measured against the same instant.
- A value of the wrong type is a programming error and raises ``TypeError`` in the evaluator, so
  the adapter must coerce (dates to ``timedelta``, counts to ``int``) before returning.
- ``mine`` and ``overdue`` are never read from the accessor (the parser rewrites them).
"""

from __future__ import annotations

from typing import Protocol


class Unknown:
    """The type of ``UNKNOWN``; a singleton so ``is`` works."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = Unknown()


class TicketFields(Protocol):
    def get(self, field: str) -> object: ...

    def is_me(self, field: str) -> bool | None: ...
