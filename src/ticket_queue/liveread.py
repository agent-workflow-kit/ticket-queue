"""One live ``ticketctl get`` of a single ticket (docs/interface.md, Commands: a key not stored).

``skip`` of a key the store does not hold reads it live, then stores it through the single writer
(``ticketstore.write_ticket``) in its own transaction; this module makes the call only, never
inside a write transaction. The fields are those of refresh step 1 plus ``description``.
"""

from __future__ import annotations

from typing import Any

from . import gateway
from .config import Config
from .exitcodes import TqError

FIELDS = (
    "key,title,type,status,assignee,reporter,priority,estimate,sprints,parent,epic,labels,"
    "due_date,created,updated,blocked,url,incomplete,description"
)
DEADLINE_S = 300.0  # the backstop of every ticketctl child


def get_ticket(cfg: Config, site: str, key: str) -> dict[str, Any]:
    """The ticket object ``ticketctl get`` returned for ``key`` on ``site``.

    Not found exits 10 ``not_found``; any other failure is ``lower_failed`` (a missing binary or
    a deadline raise their own ``TqError`` from the gateway). The object may carry
    ``requested_key`` when the key moved.
    """
    result = gateway.ticketctl(
        ["get", "--site", site, "--fields", FIELDS, key],
        pass_env=cfg.ticketctl.pass_env,
        config=cfg.ticketctl.config,
        timeout=DEADLINE_S,
    )
    data = result.data
    tickets = data.get("tickets") if isinstance(data, dict) else None
    if result.returncode == 0 and isinstance(tickets, list) and tickets:
        first = tickets[0]
        if isinstance(first, dict):
            return first
    error = result.error or {}
    if result.returncode == 10 and error.get("code") == "not_found":
        raise TqError(
            "not_found",
            f"{key} was not found on site {site}",
            details={"key": key},
        )
    raise TqError(
        "lower_failed",
        f"ticketctl get failed for {key} on site {site}",
        details={"lower_error": result.lower_error(), "key": key},
    )
