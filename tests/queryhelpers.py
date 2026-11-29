"""A dict-backed ticket for the query engine tests (the engine knows only the accessor protocol)."""

from __future__ import annotations

from typing import Any

from ticket_queue.query import UNKNOWN


class FakeTicket:
    """``values`` maps a field name to its accessor value; a missing field is known absent.

    ``me`` maps a field (``assignee``, ``reporter``) to True, False or None (unknown).
    """

    def __init__(self, me: dict[str, bool | None] | None = None, **values: Any) -> None:
        self.values = values
        self.me = me or {}
        self.asked: list[str] = []

    def get(self, field: str) -> object:
        self.asked.append(field)
        if field in self.values:
            return self.values[field]
        if field in ("labels", "claim_label", "sprint"):
            return frozenset()
        if field in ("pointed", "blocked", "claimed", "pinned", "skipped", "eligible"):
            return False
        return None

    def is_me(self, field: str) -> bool | None:
        return self.me.get(field, False)


__all__ = ["UNKNOWN", "FakeTicket"]
