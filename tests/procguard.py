"""Test safety net for child processes (used by the autouse fixtures in ``conftest.py``).

1. ``install`` wraps ``subprocess.Popen.__init__``: it refuses to start a real sibling binary
   (``ticketctl``, ``claude-session``) or a program with a side effect on the user's machine
   (``crontab``, the browser openers) unless the file carries the fake sentinel, and it records
   every launch (pid, process group, session, start time, the ``Popen`` object).
2. ``reap`` kills, at teardown, exactly what a test launched and left running: the leader (still
   unreaped, so its pid cannot have been reused), its process group while the leader lives, and
   any member of that session found by session id and start time (never by name or pattern).
   It returns what it had to kill so the fixture can fail the test for leaking.
"""

from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SENTINEL = b"TICKET_QUEUE_FAKE_BINARY"
BLOCKED = frozenset(
    {"ticketctl", "claude-session", "claude_session", "crontab", "xdg-open", "open", "wslview"}
    | {"sensible-browser", "gnome-open", "www-browser"}
)
_WRAPPERS = frozenset({"env", "nohup", "timeout", "nice", "ionice", "setsid", "uv", "uvx", "xargs"})


class RealBinaryBlocked(AssertionError):
    """A test tried to start a real sibling binary (or another blocked program)."""


def is_fake(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return SENTINEL in fh.read(2048)
    except OSError:
        return False


def _check_name(name: str, path_env: str | None) -> None:
    base = os.path.basename(name)
    if "/" in name:
        found: str | None = name if os.path.exists(name) else None
    else:
        found = shutil.which(name, path=path_env)
    candidates = {base}
    if found:
        candidates.add(os.path.basename(os.path.realpath(found)))
    hit = candidates & BLOCKED
    if hit and found and not is_fake(os.path.realpath(found)):
        raise RealBinaryBlocked(f"a test tried to run the real {sorted(hit)[0]} ({found})")


def check_launch(args: Any, executable: Any, env: Any, shell: bool) -> None:
    if shell or isinstance(args, str | bytes) or not args:
        return
    argv = [os.fsdecode(a) for a in args]
    path_env = (env or os.environ).get("PATH")
    _check_name(os.fsdecode(executable) if executable else argv[0], path_env)
    if os.path.basename(argv[0]) in _WRAPPERS:
        for item in argv[1:]:
            if os.path.basename(item) in BLOCKED:
                _check_name(item, path_env)
    for i, item in enumerate(argv[:-1]):
        if item == "-m" and argv[i + 1] in {"ticketctl", "claude_session"}:
            raise RealBinaryBlocked(f"a test tried to run the real module {argv[i + 1]}")


def _stat(pid: int) -> tuple[str, int, int, int] | None:
    """``(state, pgrp, session, starttime)`` from ``/proc`` (Linux), or ``None``."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rest = text[text.rindex(")") + 2 :].split()
    return rest[0], int(rest[2]), int(rest[3]), int(rest[19])


@dataclass
class Launch:
    popen: subprocess.Popen[Any]
    pid: int
    pgid: int
    sid: int
    start: int | None


class Launches:
    def __init__(self) -> None:
        self.items: list[Launch] = []

    def record(self, popen: subprocess.Popen[Any]) -> None:
        try:
            pgid = os.getpgid(popen.pid)
        except OSError:
            pgid = -1
        st = _stat(popen.pid)
        self.items.append(
            Launch(popen, popen.pid, pgid, st[2] if st else -1, st[3] if st else None)
        )

    def reap(self) -> list[int]:
        """Kill what is still running; return the pids killed."""
        killed: list[int] = []
        for item in self.items:
            alive = item.popen.returncode is None and item.popen.poll() is None
            if alive:
                if item.pgid == item.pid:  # the leader leads its own group and is unreaped
                    try:
                        os.killpg(item.pgid, signal.SIGKILL)
                    except OSError:
                        pass
                else:
                    item.popen.kill()
                killed.append(item.pid)
            if item.pgid == item.pid and item.start is not None:
                killed.extend(self._members(item))
            if alive:
                try:
                    item.popen.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        return killed

    @staticmethod
    def _members(item: Launch) -> list[int]:
        found: list[int] = []
        for entry in os.listdir("/proc") if os.path.isdir("/proc") else []:
            if not entry.isdigit() or int(entry) == item.pid:
                continue
            st = _stat(int(entry))
            if st is None or st[0] == "Z":
                continue
            if st[1] == item.pgid and st[2] == item.sid and item.start is not None:
                if st[3] >= item.start and _kill_exact(int(entry), st[3]):
                    found.append(int(entry))
        return found


def _kill_exact(pid: int, start: int) -> bool:
    """SIGKILL ``pid`` only while it still has start time ``start`` (pidfd when available)."""
    try:
        fd = os.pidfd_open(pid)
    except (AttributeError, OSError):
        fd = -1
    try:
        st = _stat(pid)
        if st is None or st[3] != start:
            return False
        if fd >= 0:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            os.close(fd)


def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    """Whether ``pid`` is gone (or a zombie) within ``timeout`` seconds."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = _stat(pid)
        if st is None or st[0] == "Z":
            return True
        select.select([], [], [], 0.02)
    return False


def install(launches: Launches) -> Callable[[], None]:
    """Patch ``Popen.__init__``; returns the undo function."""
    original = subprocess.Popen.__init__

    def guarded(self: subprocess.Popen[Any], args: Any, *a: Any, **kw: Any) -> None:
        executable = kw.get("executable") or (a[2] if len(a) > 2 else None)
        check_launch(args, executable, kw.get("env"), bool(kw.get("shell")))
        original(self, args, *a, **kw)
        launches.record(self)

    subprocess.Popen.__init__ = guarded  # type: ignore[method-assign]

    def undo() -> None:
        subprocess.Popen.__init__ = original  # type: ignore[method-assign]

    return undo
