"""A ``StoredTicket`` builder for the scoring, ordering and adapter tests."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from ticket_queue import model, ticketstore

from .fakes import ticket

ACTIVE = {"id": 1, "name": "S1", "state": "active", "start": None, "end": None}
FUTURE = {"id": 2, "name": "S2", "state": "future", "start": None, "end": None}
CLOSED = {"id": 3, "name": "S0", "state": "closed", "start": None, "end": None}


def stored(
    key: str = "AB-1",
    *,
    site: str = "main",
    drop: tuple[str, ...] = (),
    raw: dict[str, Any] | None = None,
    **over: Any,
) -> model.StoredTicket:
    """A stored ticket from the fake ticketctl object; ``raw`` entries are set after canonicalizing
    (so a hostile or wrong-typed value can be stored)."""
    obj = ticket(key, **{"site": site, **over})
    for name in drop:
        del obj[name]
    fields = json.loads(ticketstore.canonicalize(obj).json())
    fields.update(raw or {})
    return model.StoredTicket(
        site=site,
        key=key,
        fields=fields,
        description=None,
        description_read_at=None,
        degraded=False,
        read_at="2026-11-29T10:00:00Z",
        gone_at=None,
        hidden_at=None,
        state_since=None,
        first_seen="2026-11-01T00:00:00Z",
        last_seen="2026-11-29T10:00:00Z",
        updated_remote=None,
    )


def tombstone(key: str = "AB-1", site: str = "main") -> model.StoredTicket:
    base = stored(key, site=site)
    return replace(base, fields={"site": site, "key": key}, hidden_at="2026-11-29T10:00:00Z")


def degraded(key: str = "AB-1", site: str = "main") -> model.StoredTicket:
    return replace(stored(key, site=site), degraded=True)
