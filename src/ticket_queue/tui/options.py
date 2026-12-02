"""The startup options of ``browse`` that need no terminal (no Textual).

``refresh_interval`` resolves ``--interval`` over ``browse.refresh_interval`` and checks the
bounds: ``0`` turns the automatic refresh off, otherwise the interval is 5 seconds to 1 day (the
tool owns these bounds; the grammar of the flag and of the config key only checks the shape).
"""

from __future__ import annotations

from datetime import timedelta

from .. import grammars
from ..exitcodes import TqError

MIN_INTERVAL = timedelta(seconds=5)
MAX_INTERVAL = timedelta(days=1)


def refresh_interval(flag: str | None, configured: object) -> float | None:
    """The automatic refresh period in seconds, or None when it is off."""
    source = "--interval" if flag is not None else "browse.refresh_interval"
    raw = flag if flag is not None else configured
    if isinstance(raw, int) and not isinstance(raw, bool):
        value = timedelta(seconds=raw)
    else:
        value = grammars.parse_duration(str(raw), source)
    if value == timedelta(0):
        return None
    if not MIN_INTERVAL <= value <= MAX_INTERVAL:
        raise TqError(
            "invalid_argument",
            f"{source} must be 0 (refresh off) or between 5s and 1d",
            reason=None if flag is not None else "invalid_config",
        )
    return value.total_seconds()
