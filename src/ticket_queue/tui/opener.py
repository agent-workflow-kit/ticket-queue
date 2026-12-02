"""``o``: open a ticket's browse URL (no Textual; docs/interface.md, TUI, opener).

The URL must ``fullmatch`` the documented pattern (https only, no userinfo, ASCII, no control
characters, never starting with ``-``) and end in the row's key, so a hostile stored URL cannot
become an option, another scheme or another program's argument. It is one argv element of one of
the three openers (never a shell, never ``cmd.exe``); the program is chosen by the platform alone,
the environment is the gateway's eight names, and the child is detached with its streams on
/dev/null. Messages never echo the URL.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from .. import gateway

URL = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?/[A-Za-z0-9._~/?=&#%:@+,;-]*")
URL_MAX = 2048  # the store keeps at most 2048 characters of a URL
_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
_KEY_MAX = 128
_BEFORE_KEY = "/="  # the key is a path segment or a query value, never the tail of a longer key
OSRELEASE = Path("/proc/sys/kernel/osrelease")


class OpenerRefused(Exception):
    """The URL was refused or the opener could not start; the text is safe to show."""


def check_url(url: object, key: str) -> str:
    """``url`` when it is acceptable for ``key``; else ``OpenerRefused`` (never echoing it)."""
    if not (isinstance(key, str) and len(key) <= _KEY_MAX and _KEY.fullmatch(key)):
        raise OpenerRefused("the ticket key is not valid: not opened")
    if not isinstance(url, str) or len(url) > URL_MAX or URL.fullmatch(url) is None:
        raise OpenerRefused("the ticket's URL is not an https URL of the documented shape")
    if not url.endswith(key) or len(url) == len(key) or url[-len(key) - 1] not in _BEFORE_KEY:
        raise OpenerRefused("the ticket's URL does not end in the ticket's key")
    return url


def is_wsl(release: Path = OSRELEASE) -> bool:
    try:
        return "microsoft" in release.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


def program_for(platform: str, *, wsl: bool) -> str:
    if platform == "darwin":
        return "open"
    return "wslview" if wsl else "xdg-open"


def program_name() -> str:
    return program_for(sys.platform, wsl=is_wsl())


def open_url(url: object, key: str) -> gateway.Detached:
    """Validate ``url`` and start the opener on it. Raises ``OpenerRefused``."""
    checked = check_url(url, key)
    program = program_name()
    try:
        return gateway.spawn_null([program, checked], env=gateway.opener_env())
    except gateway.ToolNotFound:
        raise OpenerRefused(f"no opener found: install {program}") from None
    except gateway.SpawnFailed:
        raise OpenerRefused(f"{program} could not be started") from None
