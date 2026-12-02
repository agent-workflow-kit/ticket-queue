"""Helpers for the detail pane tests (issue #40): comments, a scenario with comments."""

from __future__ import annotations

from typing import Any

from tests.fakes import FakeBins, ticket


def comment(n: int, body: str, *, author: str = "Ann", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": str(1000 + n),
        "author": {"account_id": f"acct-{n}", "display_name": author},
        "own": False,
        "created": "2026-11-03T10:00:00Z",
        "updated": "2026-11-03T10:00:00Z",
        "body": body,
        "truncated": False,
        "dedupe_key_sha256": None,
        "body_sha256": None,
        "authored_by_ticketctl": False,
        "actor_kind": None,
    }
    base.update(over)
    return base


def with_comments(key: str, bodies: list[str], *, total: int | None = None, **over: Any) -> Any:
    items = [comment(i, b) for i, b in enumerate(bodies)]
    return ticket(
        key, comments={"items": items, "total": total or len(items), "truncated": False}, **over
    )


def scenario(fakebin: FakeBins, *tickets: dict[str, Any], **extra: Any) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=list(tickets),
        account={"account_id": "acct-me", "display_name": "Me"},
        **extra,
    )


def comment_calls(fakebin: FakeBins) -> list[list[str]]:
    return [a for a in fakebin.argvs("ticketctl") if "--comments" in a]
