"""The leftovers of crashed re-ranks (issue #32; docs/interface.md, Slot contract).

Each re-rank run creates ``tmp/<run_id>.lock`` first, then ``tmp/<run_id>/``, and holds an
exclusive ``flock`` on the lock file for its whole life (``rerank.bundled``). ``prune`` and the
start of each re-rank (after its lease) sweep by lock files: it takes ``tmp/<run>.lock`` with
``LOCK_NB`` and deletes ``tmp/<run>/`` only while holding that lock (no age test;
descriptor-based, no symlink followed); a lock file with no directory is removed. A run
between its lock and its directory holds its lock, so it is skipped. A directory with no lock
file is not ours to judge and is left alone.

A run that creates the lock file ``flock``s it and then checks with ``same_file`` that the path
still names the same inode (this sweep checks it too), so a sweep between create and ``flock``
cannot remove a run's lock.

``sweep_sessions`` stops and forgets the claude-session sessions of re-ranks whose ``rerank_until``
label is in the past and whose lock is free. ``dry_run`` only counts.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import gateway
from ..config import Config
from ..exitcodes import TqError

_LOCK = re.compile(r"([0-9a-f]{32})\.lock")
_RUN = re.compile(r"[0-9a-f]{32}")
_UNTIL = re.compile(r"[0-9]{1,12}")
_LIST = ["list", "--kind", "rank", "--label", "owner=ticket-queue", "--json"]
CALL_TIMEOUT_S = 30.0


def _open_tmp(state: Path) -> int | None:
    try:
        return os.open(state / "tmp", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None


def same_file(fd: int, name: str, dir_fd: int) -> bool:
    """Whether the open lock file is still the one ``name`` names (a regular file)."""
    try:
        path = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return stat.S_ISREG(held.st_mode) and (held.st_dev, held.st_ino) == (path.st_dev, path.st_ino)


def _take(dir_fd: int, name: str) -> int | None:
    """The open, exclusively locked lock file, or None (held by a live run, gone, not ours)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    if not same_file(fd, name, dir_fd):
        os.close(fd)
        return None
    return fd


def _sweep_run(dir_fd: int, run: str, dry_run: bool, notes: list[str]) -> int:
    lock = f"{run}.lock"
    fd = _take(dir_fd, lock)
    if fd is None:
        return 0
    try:
        removed = 0
        try:
            found = os.lstat(run, dir_fd=dir_fd)
        except FileNotFoundError:
            found = None
        if found is not None:
            if stat.S_ISDIR(found.st_mode):
                removed = 1
                if not dry_run:
                    shutil.rmtree(run, dir_fd=dir_fd)
            elif not dry_run:
                os.unlink(run, dir_fd=dir_fd)  # a link or file by that name: only the name goes
        if not dry_run:
            os.unlink(lock, dir_fd=dir_fd)
        return removed
    except OSError as exc:
        notes.append(f"could not remove the leftovers of re-rank run {run}: {exc.strerror}")
        return 0
    finally:
        os.close(fd)


def sweep_tmp(state: Path, *, dry_run: bool = False) -> tuple[int, list[str]]:
    """Delete the run directories whose lock is free; ``(directories, notes)``."""
    notes: list[str] = []
    try:
        dir_fd = _open_tmp(state)
    except OSError as exc:  # a symlink or a file called tmp: never followed
        return 0, [f"the tmp directory is not usable: {exc.strerror}"]
    if dir_fd is None:
        return 0, notes
    try:
        total = 0
        for name in sorted(os.listdir(dir_fd)):
            m = _LOCK.fullmatch(name)
            if m is not None:
                total += _sweep_run(dir_fd, m.group(1), dry_run, notes)
        return total, notes
    finally:
        os.close(dir_fd)


def _lock_free(state: Path, run: str) -> bool:
    try:
        dir_fd = _open_tmp(state)
    except OSError:
        return False
    if dir_fd is None:
        return True
    try:
        try:
            os.stat(f"{run}.lock", dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        fd = _take(dir_fd, f"{run}.lock")
        if fd is None:
            return False
        os.close(fd)
        return True
    finally:
        os.close(dir_fd)


def _label(labels: list[str], name: str) -> str | None:
    """The value of the one ``name=`` label; None when it is missing or given twice."""
    found = [x[len(name) + 1 :] for x in labels if x.startswith(name + "=")]
    return found[0] if len(found) == 1 else None


def _stale(row: Any, state: Path, now: datetime) -> tuple[str, bool] | None:
    """``(session id, live)`` of an expired re-rank session whose lock is free, else None."""
    if not isinstance(row, dict):
        return None
    sid, labels = row.get("csession_id"), row.get("labels")
    if not isinstance(sid, str) or not isinstance(labels, list):
        return None
    if not all(isinstance(x, str) for x in labels):
        return None
    run, until = _label(labels, "rerank"), _label(labels, "rerank_until")
    if run is None or until is None or not _RUN.fullmatch(run) or not _UNTIL.fullmatch(until):
        return None
    if int(until) >= int(now.timestamp()) or not _lock_free(state, run):
        return None
    return sid, row.get("live") is not False


def sweep_sessions(
    cfg: Config, state: Path, now: datetime, *, dry_run: bool = False
) -> tuple[int, list[str]]:
    """Stop (non-final ones, ``--grace 2s``) and forget the expired re-rank sessions."""
    if not cfg.rerank.enabled or cfg.rerank.command is not None:
        # re-rank off, or a custom command: no claude-session was started (and none is called)
        return 0, []
    pass_env = cfg.claude_session.pass_env
    try:
        listed = gateway.claude_session(_LIST, pass_env=pass_env, timeout=CALL_TIMEOUT_S)
    except TqError as err:
        if err.code == "tool_missing":
            return 0, []  # no tool, no sessions
        return 0, ["the re-rank session sweep could not list sessions"]
    rows = (listed.data or {}).get("sessions") if listed.returncode == 0 else None
    if not isinstance(rows, list):
        return 0, ["the re-rank session sweep could not read the session list"]
    total, notes = 0, []
    for row in rows:
        target = _stale(row, state, now)
        if target is None:
            continue
        sid, live = target
        if dry_run:
            total += 1
            continue
        try:
            if live:
                gateway.claude_session(
                    ["stop", sid, "--grace", "2s", "--json"],
                    pass_env=pass_env,
                    timeout=CALL_TIMEOUT_S,
                )
            done = gateway.claude_session(
                ["forget", sid, "--json"], pass_env=pass_env, timeout=CALL_TIMEOUT_S
            )
        except TqError:
            notes.append("the re-rank session sweep could not stop or forget a session")
            continue
        if done.returncode == 0:
            total += 1
        else:
            notes.append("the re-rank session sweep could not forget a session")
    return total, notes
