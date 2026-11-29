"""Where ticket-queue keeps its private state (docs/interface.md, Files)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

DIR_NAME = "ticket-queue"


def state_directory(env: Mapping[str, str] | None = None) -> Path:
    """``$XDG_STATE_HOME/ticket-queue`` (absolute), else ``~/.local/state/ticket-queue``.

    The directory itself is created (mode 0700) and verified by the first writer, ``store.Store``
    or ``logs.LogFile``; this function only names it.
    """
    environ = os.environ if env is None else env
    xdg = environ.get("XDG_STATE_HOME", "")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = environ.get("HOME") or os.path.expanduser("~")
        base = Path(home) / ".local" / "state"
    return base / DIR_NAME
