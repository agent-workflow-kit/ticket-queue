"""The exit-code table, the usage/error exception and the JSON error envelope.

One table, in code: ``ERROR_EXIT`` maps each ``error.code`` (a closed class per exit code,
``schemas/defs.json`` ``error_code``) to its exit code and ``REASONS`` lists the ``error.reason``
values each class may carry (``error_reason``). Exit 0 and 22 are results, not errors, and exit 12
may also carry a normal output (``partial_results``); see ``cli.Outcome``. Codes 11, 13 and 14 to 19
are not used in 0.x. 130 and 143 are the signal exits.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Literal

ErrorCode = Literal[
    "internal",
    "invalid_argument",
    "not_found",
    "partial_results",
    "lower_failed",
    "rerank_failed",
    "unavailable",
    "tui_missing",
    "tool_missing",
    "tool_too_old",
    "schema_newer",
    "not_implemented",
    "refused",
    "ambiguous_key",
]

EXIT_OK = 0
EXIT_NO_CANDIDATE = 22
EXIT_SIGINT = 130
EXIT_SIGTERM = 143

ERROR_EXIT: dict[str, int] = {
    "internal": 1,
    "invalid_argument": 2,
    "not_found": 10,
    "partial_results": 12,
    "lower_failed": 12,
    "rerank_failed": 12,
    "unavailable": 12,
    "tui_missing": 12,
    "tool_missing": 12,
    "tool_too_old": 12,
    "schema_newer": 12,
    "not_implemented": 12,
    "refused": 20,
    "ambiguous_key": 21,
}

# error.reason values by error.code; a class not listed takes no reason (null).
REASONS: dict[str, frozenset[str]] = {
    "invalid_argument": frozenset(
        {
            "bad_query",
            "unknown_field",
            "order_by_not_allowed",
            "invalid_config",
            "site_required",
            "claim_required",
            "human_only",
            "too_expensive",
            "invalid_interval",
            "unsafe_path",
            "too_many_labels",
            "result_file_exists",
        }
    ),
    "unavailable": frozenset({"contended"}),
    "lower_failed": frozenset({"output_too_large", "deadline", "unsafe_block"}),
    "refused": frozenset(
        {
            "claimed",
            "done",
            "gone",
            "skipped",
            "hidden",
            "holder_mismatch",
            "not_held",
            "rerank_disabled",
            "not_in_pool",
        }
    ),
}

MESSAGE_MAX = 4096  # schemas/defs.json error_body.message maxLength


class TqError(Exception):
    """A failure that maps to the exit-code table and prints as the error envelope."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code not in ERROR_EXIT:
            raise ValueError(f"unknown error code: {code!r}")
        if reason is not None and reason not in REASONS.get(code, frozenset()):
            raise ValueError(f"reason {reason!r} is not allowed for error code {code!r}")
        self.code: ErrorCode = code
        self.message = message
        self.reason = reason
        self.details: dict[str, Any] = details or {}

    @property
    def exit_code(self) -> int:
        return ERROR_EXIT[self.code]


_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def mark_unsafe(text: str) -> str:
    """Replace control, format, surrogate, private, unassigned and odd space characters.

    Each becomes a ``<U+XXXX>`` marker, so text that is not the tool's own never reaches a terminal
    raw. TODO(#7): replace this local stand-in with the shared sanitizer.
    """
    out: list[str] = []
    for ch in text:
        if unicodedata.category(ch) in _UNSAFE_CATEGORIES or (ch.isspace() and ch != " "):
            out.append(f"<U+{ord(ch):04X}>")
        else:
            out.append(ch)
    return "".join(out)


def safe_message(message: str) -> str:
    """The message as printed: marked, then cut to the schema's maximum length."""
    return mark_unsafe(message[: MESSAGE_MAX * 2])[:MESSAGE_MAX]


def envelope(err: TqError) -> dict[str, Any]:
    """The error envelope of ``schemas/cli/error.json``."""
    return {
        "error": {
            "code": err.code,
            "message": safe_message(err.message),
            "reason": err.reason,
            "details": err.details,
        }
    }
