"""The failure of a re-rank document: a reason from the closed set of ``schemas/defs.json``.

A message never echoes document content (the output is untrusted model output), so it can be
logged and shown as is.
"""

from __future__ import annotations

REASONS = frozenset(
    {
        "input_invalid",
        "output_invalid",
        "artifact_invalid",
        "run_id_mismatch",
        "marker_mismatch",
        "keys_mismatch",
    }
)


class DocumentError(Exception):
    """A document broke its contract; ``reason`` is the ``rerank`` log reason."""

    def __init__(self, reason: str, message: str) -> None:
        if reason not in REASONS:
            raise ValueError(f"unknown re-rank document reason: {reason!r}")
        super().__init__(message)
        self.reason = reason
