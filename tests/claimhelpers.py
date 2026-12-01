"""Helpers for the ``claim`` tests (issue #25): a fake ticketctl scenario and claim-row peeks."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from .fakes import FakeBins, ticket
from .manualhelpers import config_file, fails, ok
from .readhelpers import ACTIVE, OLD, sql

TS = "%Y-%m-%dT%H:%M:%SZ"


def good(key: str, **over: Any) -> dict[str, Any]:
    """A live ticket that passes every default rule (an active sprint, a fixed old age)."""
    over.setdefault("sprints", [ACTIVE])
    over.setdefault("created", OLD)
    return ticket(key, **over)


def live(fakebin: FakeBins, *tickets: dict[str, Any], **extra: Any) -> None:
    fakebin.scenario(
        "ticketctl", sites=["main"], default_site="main", tickets=list(tickets), **extra
    )


def when(text: str) -> datetime:
    return datetime.strptime(text, TS).replace(tzinfo=UTC)


def claim_rows() -> list[dict[str, Any]]:
    cols = "site, key, claimed_key, holder, labels_json, claimed_at, renewed_at, expires_at, ttl_s"
    names = cols.replace(" ", "").split(",")
    return [
        dict(zip(names, r, strict=True)) for r in sql(f"SELECT {cols} FROM claims ORDER BY key")
    ]


def claim(
    capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str, code: int = 0
) -> dict[str, Any]:
    assert code == 0
    return ok(capsys, cfg, "claim", *argv, schema="claim")


__all__ = [
    "ACTIVE",
    "OLD",
    "FakeBins",
    "Path",
    "claim",
    "claim_rows",
    "config_file",
    "fails",
    "good",
    "live",
    "ok",
    "sql",
    "when",
]
