"""The default actor, ``actor_source`` and the human-only test for ``--force``.

The default actor is ``human:<me.name>`` when stdin is a TTY, else ``auto:unknown``. ``--force``
needs ``/dev/tty`` to open, stderr to be a TTY and a ``human:`` actor, else exit 2
``invalid_argument``, reason ``human_only``. The probes are injectable so tests need no terminal.
"""

from __future__ import annotations

import getpass
import os
import re
import sys
from collections.abc import Callable

from .exitcodes import TqError

ACTOR_NAME_MAX = 64
_NAME_BAD = re.compile(r"[^A-Za-z0-9._@-]")
_ACTOR = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")  # interface.md identifier grammars


def normalize_me_name(raw: str) -> str:
    """The OS username normalized to the actor-name grammar (bad characters become ``_``)."""
    name = _NAME_BAD.sub("_", raw)[:ACTOR_NAME_MAX]
    return name or "unknown"


def os_me_name() -> str:
    """The default ``me.name``: the OS user (``Config.me_name`` prefers a configured value)."""
    try:
        return normalize_me_name(getpass.getuser())
    except Exception:  # no passwd entry, no USER: an anonymous actor is still valid
        return "unknown"


def stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def stderr_is_tty() -> bool:
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def can_open_tty() -> bool:
    """True when the process has a controlling terminal it can open (``/dev/tty``)."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        return False
    os.close(fd)
    return True


def default_actor(*, stdin_is_tty: bool, me_name: str) -> str:
    return f"human:{me_name}" if stdin_is_tty else "auto:unknown"


def resolve_actor(flag: str | None, *, stdin_is_tty: bool, me_name: str) -> tuple[str, str]:
    """Return ``(actor, actor_source)``; the source is ``flag`` or ``default`` (here)."""
    if flag is not None:
        if _ACTOR.fullmatch(flag) is None:
            raise TqError(
                "invalid_argument",
                f"--actor must match human:<name> or auto:<name> (name: 1 to {ACTOR_NAME_MAX} "
                f"characters from A-Z a-z 0-9 . _ @ -), got {flag!r}",
            )
        return flag, "flag"
    return default_actor(stdin_is_tty=stdin_is_tty, me_name=me_name), "default"


def require_human(
    actor: str,
    *,
    can_open_tty: Callable[[], bool] | None = None,
    stderr_is_tty: Callable[[], bool] | None = None,
) -> None:
    """Raise exit 2 ``human_only`` unless a human at a terminal is running the command.

    The probes default to this module's functions, looked up at call time so tests can replace them.
    """
    open_probe = can_open_tty or globals()["can_open_tty"]
    stderr_probe = stderr_is_tty or globals()["stderr_is_tty"]
    if actor.startswith("human:") and open_probe() and stderr_probe():
        return
    raise TqError(
        "invalid_argument",
        "--force needs a human at a terminal: /dev/tty must open, stderr must be a terminal "
        "and the actor must be human:",
        reason="human_only",
    )
