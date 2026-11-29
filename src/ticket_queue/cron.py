"""The managed crontab block: ``cron install`` and ``cron uninstall`` (docs/interface.md, Cron).

The block is the only thing this module ever changes in the user's crontab. Every other byte (CRLF,
a missing final newline, text that is not UTF-8) is carried through as read: the crontab is split
on ``\\n`` only and decoded with ``surrogateescape``.

Safety rules, in one place:

- Nothing in the block can come from untrusted text. Every path that reaches a cron line must match
  ``[A-Za-z0-9_@+=:,./-]`` and is single-quoted, so neither the shell nor cron (which treats ``%``
  specially) can read it as anything but a word. The interval is one of a closed list.
- A block is replaced or removed only when every line in it is one this tool writes. A duplicate or
  unbalanced marker, or a foreign line inside a block, refuses (exit 12, ``unsafe_block``) and
  changes nothing.
- The crontab is read and planned without a lock. Only when the text would change does the command
  take ``cron.lock`` in the (verified, private) state directory, read and plan again, keep the text
  it replaces in ``crontab.previous`` and, right before writing, read once more and refuse (exit 12,
  ``unavailable``, ``contended``) when it changed. ``crontab`` has no compare-and-set, so an edit
  made by another program in the instant between that last read and the write is still lost (the
  previous text is then in ``crontab.previous``).
- A command that changes nothing, and ``--dry-run``, never touch the state directory.
- Every process runs through ``gateway.crontab``; tests put a fake ``crontab`` on ``PATH``.
"""

from __future__ import annotations

import fcntl
import grp
import os
import pwd
import re
import shutil
import stat
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from . import gateway, logs, statedir
from .exitcodes import TqError

DEFAULT_INTERVAL = "15m"
SYSTEM_DIRS: tuple[str, ...] = ("/usr/local/bin", "/usr/bin", "/bin")
SIBLINGS = ("ticketctl", "claude-session")
LOCK_WAIT = 10.0  # seconds to wait for cron.lock before exit 12 ``contended``

VERSION = 1
END_LINE = "# ticket-queue managed end"
_START = re.compile(r"^# ticket-queue managed v[0-9]+ every=\S+$")
_SAFE = re.compile(r"[A-Za-z0-9_@+=:,./-]+")
_BLANKS = " \t\r\n"
_PRUNE_SCHEDULE = "17 3 * * *"
_GUARD_FAILED = "{ echo 'ticket-queue: env file guard failed' >&2; exit 1; }"
LOCK_NAME = "cron.lock"
PREVIOUS_NAME = "crontab.previous"


def _euid() -> int:
    return os.geteuid()


def _unsafe(message: str) -> TqError:
    return TqError("invalid_argument", message, reason="unsafe_path")


# --- the block ---------------------------------------------------------------------------------


def schedule(interval: str) -> str:
    """The cron time fields of an accepted interval (``grammars.CRON_INTERVALS``)."""
    count = int(interval[:-1])
    if interval == "24h":
        return "0 0 * * *"
    if interval.endswith("m"):
        return f"*/{count} * * * *"
    return f"0 */{count} * * *"


def path_entries(tool_dirs: Sequence[str], system_dirs: Sequence[str]) -> list[str]:
    """``PATH=`` directories: the tools' own (deduplicated), then the fixed system ones last.

    A tool directory that is one of the system ones is listed only in its fixed place, so the
    value always ends with the system list and ``uninstall`` can recognize it.
    """
    out: list[str] = []
    for directory in tool_dirs:
        if directory not in system_dirs and directory not in out:
            out.append(directory)
    return [*out, *system_dirs]


def _guard(env_file: str | None) -> str:
    if env_file is None:
        return ""
    # Only the ownership and link check can fail the guard; the status of the sourced file is
    # ignored, so an env file whose last command is false does not stop the run.
    q = f"'{env_file}'"
    return f"[ -O {q} ] && [ ! -L {q} ] || {_GUARD_FAILED}; . {q}; "


def build_block(
    interval: str, tq: str, path_dirs: Sequence[str], env_file: str | None
) -> list[str]:
    """The lines of the block (no line ends). Every path must already have passed the checks."""
    guard = _guard(env_file)
    return [
        f"# ticket-queue managed v{VERSION} every={interval}",
        "PATH=" + ":".join(path_dirs),
        f"{schedule(interval)} {guard}'{tq}' refresh --quiet",
        f"{_PRUNE_SCHEDULE} {guard}'{tq}' prune --quiet",
        END_LINE,
    ]


def _own_line(line: str) -> bool:
    """Whether ``line`` is one the tool writes inside its block (never the markers)."""
    text = line.rstrip(_BLANKS)
    p = _SAFE.pattern
    if text.startswith("PATH="):
        entries = text[5:].split(":")
        fixed = list(SYSTEM_DIRS)
        return (
            entries[-len(fixed) :] == fixed
            and all(re.fullmatch(r"/[A-Za-z0-9_@+=,./-]*", e) for e in entries)
            and len(entries) >= len(fixed)
        )
    guard = (
        "(?:"
        + re.escape("[ -O '")
        + p
        + re.escape("' ] && [ ! -L '")
        + p
        + re.escape(f"' ] || {_GUARD_FAILED}; . '")
        + p
        + re.escape("'; ")
        + ")?"
    )
    sched = r"(?:\*/[0-9]{1,2} \* \* \* \*|0 \*/[0-9]{1,2} \* \* \*|0 0 \* \* \*)"
    for when, verb in ((sched, "refresh"), (re.escape(_PRUNE_SCHEDULE), "prune")):
        pattern = when + " " + guard + "'" + p + "' " + verb + " --quiet"
        if re.fullmatch(pattern, text):
            return True
    return False


# --- the crontab text --------------------------------------------------------------------------


def split_lines(text: str) -> list[str]:
    """Lines with their ``\\n`` kept; only ``\\n`` separates lines (``\\r`` stays in the line)."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _marker_text(line: str) -> str:
    """The line without its ``\\n`` and one ``\\r`` (CRLF); any other trailing byte stays."""
    text = line[:-1] if line.endswith("\n") else line
    return text[:-1] if text.endswith("\r") else text


def _is_start(line: str) -> bool:
    return _START.fullmatch(_marker_text(line)) is not None


def _is_end(line: str) -> bool:
    return _marker_text(line) == END_LINE


def _unsafe_block(why: str) -> TqError:
    return TqError(
        "lower_failed",
        f"the crontab has a ticket-queue block this tool will not change ({why}); "
        "fix it by hand with `crontab -e`",
        reason="unsafe_block",
    )


def find_block(lines: Sequence[str]) -> tuple[int, int] | None:
    """The ``(first, last + 1)`` line numbers of the block, or ``None`` when there is none.

    Raises ``unsafe_block`` for a duplicate or unbalanced marker and for a foreign line inside a
    terminated block. A block without its end line (written by another program) is the header and
    the directly following lines in this tool's own formats.
    """
    starts = [i for i, line in enumerate(lines) if _is_start(line)]
    ends = [i for i, line in enumerate(lines) if _is_end(line)]
    if len(starts) > 1:
        raise _unsafe_block("more than one start line")
    if len(ends) > 1:
        raise _unsafe_block("more than one end line")
    if not starts:
        if ends:
            raise _unsafe_block("an end line without a start line")
        return None
    first = starts[0]
    if ends:
        if ends[0] < first:
            raise _unsafe_block("the end line comes before the start line")
        for line in lines[first + 1 : ends[0]]:
            if not _own_line(line):
                raise _unsafe_block("another line sits inside the block")
        return first, ends[0] + 1
    last = first + 1
    while last < len(lines) and _own_line(lines[last]):
        last += 1
    return first, last


def plan_install(old: str, block: Sequence[str]) -> str:
    """The crontab text with the block installed (replaced in place, or appended)."""
    lines = split_lines(old)
    new_block = [line + "\n" for line in block]
    span = find_block(lines)
    if span is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"  # the only byte added to a line that is not ours
        return "".join(lines + new_block)
    first, stop = span
    if not lines[stop - 1].endswith("\n"):  # the block ended the file without a newline
        new_block[-1] = block[-1]
    return "".join(lines[:first] + new_block + lines[stop:])


def plan_uninstall(old: str) -> str:
    """The crontab text without the block (unchanged when there is none)."""
    lines = split_lines(old)
    span = find_block(lines)
    if span is None:
        return old
    return "".join(lines[: span[0]] + lines[span[1] :])


# --- paths -------------------------------------------------------------------------------------


def _check_chars(path: str, what: str) -> None:
    if not _SAFE.fullmatch(path) or "\n" in path:
        raise _unsafe(
            f"{what} has a character outside [A-Za-z0-9_@+=:,./-] and cannot go in a cron line"
        )


def _user_gid() -> int:
    """The primary group of the user running the command."""
    return pwd.getpwuid(_euid()).pw_gid


def _real_private_group(gid: int) -> bool:
    """Whether ``gid`` has no member but its owner (no listed member, no other primary user)."""
    try:
        if grp.getgrgid(gid).gr_mem:
            return False
    except KeyError:
        return False
    return not any(p.pw_gid == gid and p.pw_uid != _euid() for p in pwd.getpwall())


_private_group = _real_private_group


def _group_alone(st: os.stat_result) -> bool:
    """A group only its owner belongs to: root's own, or the user's private primary group."""
    if st.st_uid == 0 and st.st_gid == 0:
        return True
    return st.st_uid == _euid() and st.st_gid == _user_gid() and _private_group(st.st_gid)


def _check_dir(directory: str, what: str) -> None:
    """Absolute, owned by root or the user, not writable by others or by a shared group."""
    if not os.path.isabs(directory):
        raise _unsafe(f"{what} is not an absolute directory")
    st = os.stat(directory)
    if st.st_uid not in (0, _euid()):
        raise _unsafe(f"{what} is owned by neither root nor you")
    mode = st.st_mode
    if mode & stat.S_IWOTH:
        raise _unsafe(f"{what} is writable by others; run chmod o-w {directory}")
    if mode & stat.S_IWGRP and not _group_alone(st):
        raise _unsafe(f"{what} is writable by a group others can use; run chmod g-w {directory}")


def check_env_file(path: str) -> None:
    """The env file rules of ``cron install`` (``validate`` repeats them)."""
    if not os.path.isabs(path):
        raise _unsafe("cron.env_file must be an absolute path")
    _check_chars(path, "cron.env_file")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise _unsafe(f"cron.env_file cannot be read ({exc.strerror})") from None
    if not stat.S_ISREG(st.st_mode):
        raise _unsafe("cron.env_file is not a regular file")
    if st.st_uid != _euid():
        raise _unsafe("cron.env_file is not owned by you")
    if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):
        raise _unsafe("cron.env_file must have mode 0600 or 0400")
    parent = os.path.dirname(path)
    pst = os.stat(parent)
    if pst.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or pst.st_uid not in (0, _euid()):
        raise _unsafe("the directory of cron.env_file must be yours and not writable by others")


def _ticket_queue_path() -> str:
    found = shutil.which("ticket-queue")
    path = os.path.abspath(found if found else sys.argv[0])  # abspath never resolves links
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        raise TqError(
            "invalid_argument",
            "cannot find an executable ticket-queue to run from cron: put it on PATH",
        )
    _check_chars(path, "the ticket-queue path")
    check_binary(path)
    return path


def check_binary(path: str) -> None:
    """The file the cron line runs, links followed: root's or yours, same write rule as a dir."""
    real = os.path.realpath(path)
    st = os.stat(real)
    if st.st_uid not in (0, _euid()):
        raise _unsafe("the ticket-queue file is owned by neither root nor you")
    if st.st_mode & stat.S_IWOTH:
        raise _unsafe("the ticket-queue file is writable by others; run chmod o-w on it")
    if st.st_mode & stat.S_IWGRP and not _group_alone(st):
        raise _unsafe(
            "the ticket-queue file is writable by a group others can use; run chmod g-w on it"
        )
    _check_dir(os.path.dirname(real), f"the directory of {os.path.basename(real)}")


def _plan_block(interval: str, env_file: str | None) -> list[str]:
    if env_file is not None:
        check_env_file(env_file)
    tq = _ticket_queue_path()
    tool_dirs = [os.path.dirname(tq)]
    for name in SIBLINGS:
        found = shutil.which(name)
        if found:
            tool_dirs.append(os.path.dirname(found))
    for directory in tool_dirs:
        _check_chars(directory, "a PATH directory")
        if ":" in directory:
            raise _unsafe("a PATH directory contains ':'")
        _check_dir(directory, f"the directory {directory}")
    system = [d for d in SYSTEM_DIRS]
    for directory in system:
        if os.path.isdir(directory):
            _check_dir(directory, f"the directory {directory}")
    return build_block(interval, tq, path_entries(tool_dirs, system), env_file)


# --- the crontab program -----------------------------------------------------------------------


def _read() -> str:
    done = gateway.crontab(["-l"])
    if done.returncode == 0:
        return done.stdout
    if done.returncode == 1 and "no crontab for" in done.stderr:
        return ""
    raise TqError(
        "lower_failed",
        f"crontab -l failed (exit {done.returncode})",
        details={"tool": "crontab", "exit": done.returncode},
    )


def _write(text: str) -> None:
    done = gateway.crontab(["-r"] if text == "" else ["-"], stdin=None if text == "" else text)
    if done.returncode != 0:
        raise TqError(
            "lower_failed",
            f"crontab failed to write the new crontab (exit {done.returncode}); it is unchanged",
            details={"tool": "crontab", "exit": done.returncode},
        )


@contextmanager
def _locked() -> Iterator[int]:
    """Hold ``cron.lock`` in the verified private state directory; yields its descriptor."""
    dir_fd = logs._open_directory(  # pyright: ignore[reportPrivateUsage]
        statedir.state_directory(), create=True, what="the state directory"
    )
    assert dir_fd is not None
    try:
        fd = logs._open_file(  # pyright: ignore[reportPrivateUsage]
            dir_fd, LOCK_NAME, os.O_RDWR, create=True
        )
        assert fd is not None
        try:
            deadline = time.monotonic() + LOCK_WAIT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TqError(
                            "unavailable",
                            "another ticket-queue cron command is changing the crontab",
                            reason="contended",
                        ) from None
                    time.sleep(0.05)
            yield dir_fd
        finally:
            os.close(fd)  # closing releases the lock
    finally:
        os.close(dir_fd)


def _save_previous(dir_fd: int, text: str) -> None:
    """Keep the text about to be replaced; an empty crontab is nothing worth keeping."""
    if text == "":
        return
    tmp = PREVIOUS_NAME + ".tmp"
    try:
        try:
            os.unlink(tmp, dir_fd=dir_fd)  # a stale file from a crash; never written through
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(tmp, flags, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(text.encode("utf-8", errors="surrogateescape"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, PREVIOUS_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError as exc:
        raise TqError("internal", f"cannot keep the previous crontab: {exc.strerror}") from None


def _transaction(plan: Callable[[str], str], *, dry_run: bool) -> tuple[str, str]:
    """Read, plan, and (unless a dry run or no change) write. Returns ``(old, new)``."""
    old = _read()
    new = plan(old)
    if dry_run or new == old:
        return old, new
    with _locked() as dir_fd:
        old = _read()  # another program may have written since the first read: plan again
        new = plan(old)
        if new == old:
            return old, new
        _save_previous(dir_fd, old)
        if _read() != old:  # an editor got in between; crontab has no compare-and-set
            raise TqError(
                "unavailable",
                "the crontab changed while ticket-queue was editing it; run the command again",
                reason="contended",
            )
        _write(new)
    return old, new


# --- the commands ------------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallResult:
    changed: bool
    interval: str
    block: list[str]
    dry_run: bool

    def data(self) -> dict[str, object]:
        return {
            "installed": True,
            "changed": self.changed,
            "interval": self.interval,
            "block": self.block,
            "dry_run": self.dry_run,
        }

    def text(self) -> str:
        if self.dry_run:
            head = "would change the crontab block" if self.changed else "the block is current"
            return "\n".join([f"{head} (every {self.interval}):", *self.block]) + "\n"
        verb = "installed" if self.changed else "already installed"
        return f"cron block {verb} (every {self.interval})\n"


@dataclass(frozen=True)
class UninstallResult:
    removed: bool
    dry_run: bool

    def data(self) -> dict[str, object]:
        return {"removed": self.removed, "dry_run": self.dry_run}

    def text(self) -> str:
        if self.dry_run:
            return "would remove the cron block\n" if self.removed else "no cron block to remove\n"
        return "cron block removed\n" if self.removed else "no cron block to remove\n"


def install(
    interval: str | None = None, env_file: str | None = None, *, dry_run: bool = False
) -> InstallResult:
    """Install or replace the block. ``interval`` is already validated by the grammar."""
    interval = interval or DEFAULT_INTERVAL
    block = _plan_block(interval, env_file)
    old, new = _transaction(lambda text: plan_install(text, block), dry_run=dry_run)
    return InstallResult(new != old, interval, block, dry_run)


def uninstall(*, dry_run: bool = False) -> UninstallResult:
    """Remove the block; no block is success with ``removed`` false."""
    old, new = _transaction(plan_uninstall, dry_run=dry_run)
    return UninstallResult(new != old, dry_run)
