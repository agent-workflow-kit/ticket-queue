"""The one failure table of a board's refresh (docs/interface.md, refresh; issue #19).

``classify`` maps a failed fetch (``FetchFailure``) to the board's status and the error it
reports; ``record_failure`` stores that on the ``boards`` row inside the caller's write
transaction (rows, member rows, the watermark and ``last_full_at`` are not touched: a failed fetch
commits nothing else). ``retry_after`` is a not-before time: ``retry_remaining`` is what the
refresh asks before it calls ticketctl for the board again.

Nothing from ticketctl's text is copied into a message: the messages are fixed, and only the
codes and reasons (cut and printable-only, as ``lower_error`` carries them) and a ``token_env``
that is a plain environment variable name are shown.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .fetch import MAX_RETRY_AFTER_S, FetchFailure, parse_ts
from .store import Tx, format_ts

# A refresh whose selected board ends in one of these exits 12 (``excluded`` and ``ok`` never do).
FAILING_STATUSES = frozenset({"refresh_failed", "truncated", "disabled"})

_DISABLING = frozenset(
    {"invalid_query", "invalid_value", "unknown_site", "unknown_field", "invalid_config"}
) | frozenset({"ambiguous_site"})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_AUTH = frozenset({"auth_required", "bad_credentials"})
_CURSOR = frozenset({"cursor_expired", "cursor_invalid"})


@dataclass(frozen=True)
class Failure:
    """A failed fetch as the board reports it."""

    status: str  # refresh_failed or disabled
    code: str  # the error code: lower_failed, or invalid_argument for a configuration error
    reason: str | None
    message: str
    lower_error: dict[str, Any] | None = None
    retry_after_s: int | None = None
    token_env: str | None = None

    def error_body(self) -> dict[str, Any]:
        """The ``error_body`` stored in ``boards.error_json`` and shown by the boards output."""
        body: dict[str, Any] = {"code": self.code, "message": self.message, "reason": self.reason}
        details: dict[str, Any] = {}
        if self.lower_error is not None:
            details["lower_error"] = self.lower_error
        if self.token_env is not None:
            details["token_env"] = self.token_env
        if details:
            body["details"] = details
        return body


@dataclass(frozen=True)
class Transition:
    """A board's status change at one refresh (``post-refresh`` reports ``previous_status``)."""

    board: str
    previous_status: str | None
    status: str
    status_since: str
    changed: bool


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if c.isprintable())[:64]


def _lower(lower: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(lower, dict):
        return None
    exit_code = lower.get("exit")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code < 0:
        exit_code = 0
    return {
        "tool": "ticketctl",
        "exit": exit_code,
        "code": _clean(lower.get("code")),
        "reason": _clean(lower.get("reason")),
    }


def _retry(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, MAX_RETRY_AFTER_S)


def classify(failure: FetchFailure) -> Failure:
    """The status and error of a failed fetch (the table of docs/interface.md, refresh)."""
    lower = _lower(failure.lower_error)
    if failure.kind == "invalid_config":
        return Failure(
            "disabled", "invalid_argument", "invalid_config",
            "a board source value cannot be passed to ticketctl; fix the config", lower,
        )  # fmt: skip
    if failure.kind == "gateway":
        reason = failure.reason if failure.reason in {"deadline", "output_too_large"} else None
        return Failure(
            "refresh_failed", "lower_failed", reason, "the ticketctl call could not finish"
        )
    if failure.kind != "ticketctl":  # invalid_response and anything new
        return Failure(
            "refresh_failed", "lower_failed", None, "ticketctl returned an unusable answer"
        )
    tokens = {t for t in (failure.code, failure.reason) if t}
    if "rate_limited" in tokens:
        retry = _retry(failure.retry_after_s)
        message = "ticketctl is rate limited"
        if retry is not None:
            message += "; the board is not called until retry_after"
        return Failure("refresh_failed", "lower_failed", None, message, lower, retry_after_s=retry)
    if tokens & _CURSOR:
        return Failure(
            "refresh_failed", "lower_failed", None,
            "ticketctl rejected the search cursor again after one restart", lower,
        )  # fmt: skip
    if tokens & _DISABLING:
        return Failure(
            "disabled", "invalid_argument", "invalid_config",
            "ticketctl rejected the board's configuration; fix the config", lower,
        )  # fmt: skip
    if tokens & _AUTH:
        env = failure.token_env if isinstance(failure.token_env, str) else None
        env = env if env is not None and _ENV_NAME.fullmatch(env) else None
        named = f"; set the environment variable {env}" if env else ""
        return Failure(
            "refresh_failed", "lower_failed", None,
            f"ticketctl has no valid credentials{named}", lower, token_env=env,
        )  # fmt: skip
    return Failure("refresh_failed", "lower_failed", None, "ticketctl failed", lower)


def record_failure(tx: Tx, board: str, failure: Failure) -> Transition:
    """Mark ``board`` with ``failure`` (inside the caller's write transaction)."""
    now = format_ts(tx.store.now)
    row = tx.conn.execute(
        "SELECT status, status_since FROM boards WHERE name = ?", (board,)
    ).fetchone()
    old_status, old_since = row if row else (None, None)
    since = old_since if old_status == failure.status and old_since else now
    retry = (
        None
        if failure.retry_after_s is None
        else format_ts(tx.store.now + timedelta(seconds=failure.retry_after_s))
    )
    error = json.dumps(failure.error_body(), sort_keys=True, separators=(",", ":"))
    tx.conn.execute(
        "INSERT INTO boards (name, status, status_since, error_json, retry_after, truncated) "
        "VALUES (?,?,?,?,?,0) ON CONFLICT(name) DO UPDATE SET status=excluded.status, "
        "status_since=excluded.status_since, error_json=excluded.error_json, "
        "retry_after=excluded.retry_after, truncated=0",
        (board, failure.status, since, error, retry),
    )
    return Transition(board, old_status, failure.status, since, old_status != failure.status)


def retry_remaining(row: Mapping[str, Any] | None, now: Any) -> int | None:
    """Seconds until a rate-limited board may be called again; ``None`` when it may be now.

    Only a ``refresh_failed`` board is held, and an unreadable stored time holds nothing. A stored
    ``retry_after`` is at most a day ahead of its write, so a time more than a day ahead (the
    clock stepped back) holds nothing.
    """
    if row is None or row.get("status") != "refresh_failed":
        return None
    until = parse_ts(row.get("retry_after"))
    if until is None:
        return None
    seconds = (until - now).total_seconds()
    if seconds <= 0:
        return None
    remaining = math.ceil(seconds)
    return None if remaining > MAX_RETRY_AFTER_S else remaining


def affects_exit(status: str | None) -> bool:
    """Whether a board that ends in ``status`` makes ``refresh`` exit 12."""
    return status in FAILING_STATUSES


def refresh_exit(statuses: Mapping[str, str | None]) -> int:
    """0, or 12 when a selected board ended failed, truncated or disabled (never for excluded)."""
    return 12 if any(affects_exit(s) for s in statuses.values()) else 0
