"""``log.jsonl``: the append-only operational log, its rotation and the ``export`` reader.

One JSON object per line (``schemas/log.json``). Rules (docs/interface.md, Audit and log):

- A record is written with one ``write`` call on an ``O_APPEND`` descriptor opened by path inside
  every ``append`` (never kept open), with ``O_NOFOLLOW`` and the opened inode compared with the
  path's, so a rotation by another process is seen and a swapped path is refused.
- ``seq`` is one more than the larger of the caller's stored counter (``floor_seq``) and the last
  valid ``seq`` of the log, read under the same lock as the append: the scan starts at the end of
  the newest non-empty file and extends backward in bounded 64 KiB chunks until a valid record is
  found or the file starts, and only then falls through to the next older file. A complete record
  whose newline is missing counts. A line whose change was rolled back therefore keeps its ``seq``
  unique and file order equals ``seq`` order.
- Rotation (by ``log.max_bytes``, keeping ``log.keep`` files named ``log.jsonl.1`` newest to
  ``log.jsonl.<keep>`` oldest) happens inside the same locked call, before the new line is written.
- The files are exactly mode 0600 in a directory of exactly mode 0700. Nothing here takes ticket
  text: a string with an unsafe character is refused, never repaired. Readers skip every line that
  is not a valid record (a crash can leave a partial last line; the next append starts on a fresh
  line). Both ``append`` and ``check_record`` enforce the per-field types, enums, patterns and
  limits of ``schemas/log.json``.

The lock is a private ``log.lock`` file next to the log; every ``append`` takes it, whatever other
lock the caller holds, so a reader's shared lock always keeps a rotation out.

Lock order (the store, ``store.Tx.append_log``): the store's write lock (SQLite ``BEGIN
IMMEDIATE``) is taken first and ``log.lock`` inside it, for the span of one ``append`` only. Nothing
takes the store's write lock while holding ``log.lock`` (``export`` holds only ``log.lock``), so the
two cannot deadlock.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import grammars, render, statedir
from .exitcodes import TqError

LOG_NAME = "log.jsonl"
LOCK_NAME = "log.lock"
SCHEMA_VERSION = 1

MAX_RECORD_BYTES = 16 * 1024  # one line, newline included
MAX_DEPTH = 6
MAX_SEQ = 2**53 - 1  # the largest integer every JSON reader keeps exactly
EFFECTIVE_KEEP_MAX = 200  # config allows more; rotated files beyond this many are never kept
TAIL_BYTES = 64 * 1024  # the chunk the last seq is looked for in, scanning backward
CHUNK_BYTES = TAIL_BYTES
LOCK_WAIT_S = 10.0
_CHUNK = CHUNK_BYTES

_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_ACTOR = re.compile(r"(?:human|auto):[A-Za-z0-9._@-]{1,64}")
_EVENT_ID = re.compile(r"[A-Za-z0-9._:-]{8,64}")
_DECISION_ID = re.compile(r"[A-Za-z0-9._:@/-]{1,128}")
_SIZE = re.compile(r"([0-9]{1,9})(B|KiB|MiB|GiB)")
_SIZE_UNIT = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
_LEVELS = frozenset({"debug", "info", "warn", "error"})
_SOURCES = frozenset({"flag", "default", "tui", "system"})

# event -> (required fields, optional fields) beyond the common ones. A test compares this table
# with schemas/log.json so the two cannot drift.
EVENT_FIELDS: dict[str, tuple[list[str], list[str]]] = {
    "refresh": (["board", "status", "counts", "duration_ms"], ["mode", "error_code"]),
    "claim": (
        ["key", "site", "requested_keys", "renewed", "expires_at"],
        ["labels", "board", "holder"],
    ),
    "release": (
        ["key", "site", "requested_keys", "failed", "reason"],
        ["labels", "tty", "board", "holder", "forced", "consecutive_failures"],
    ),
    "auto_skip": (["key", "site", "requested_keys", "failures"], ["labels"]),
    "pin": (["key", "site", "requested_keys", "pin_position"], ["labels", "tty", "expires_at"]),
    "unpin": (["key", "site", "requested_keys"], ["labels", "tty"]),
    "move": (["key", "site", "requested_keys", "to"], ["labels", "tty", "from"]),
    "skip": (
        ["key", "site", "requested_keys", "source"],
        ["labels", "tty", "until", "reason_bytes"],
    ),
    "unskip": (["key", "site", "requested_keys"], ["labels", "tty"]),
    "pin_dropped": (["key", "site", "requested_keys", "reason"], ["labels"]),
    "rerank": (
        ["board", "outcome"],
        ["reason", "run_id", "duration_ms", "cost_usd", "sandbox_active", "candidates_dropped"],
    ),
    "rerank_skipped": (["board", "reason"], []),
    "prune": (["counts"], ["dry_run"]),
    "hook_failed": (["hook", "event_id", "attempts", "final"], ["exit", "timed_out"]),
}
COMMON_REQUIRED = ("event", "seq", "ts", "actor", "actor_source", "decision_ids")
COMMON_OPTIONAL = ("v", "level", "event_id")


class InvalidRecord(ValueError):
    """A record that must not be written (or, when reading, a line that is not a record)."""


def _unsafe(message: str) -> TqError:
    return TqError("invalid_argument", message, reason="unsafe_path")


# --- configuration helpers ------------------------------------------------------------------------


def parse_size(raw: str) -> int:
    """``log.max_bytes`` (``^[0-9]{1,9}(B|KiB|MiB|GiB)$``) in bytes."""
    m = _SIZE.fullmatch(raw)
    if m is None:
        raise ValueError(f"not a size: {raw!r}")
    return int(m.group(1)) * _SIZE_UNIT[m.group(2)]


def default_directory(env: Mapping[str, str] | None = None) -> Path:
    """The private state directory (``statedir.state_directory``), where ``log.jsonl`` lives."""
    return statedir.state_directory(env)


# --- record validation ----------------------------------------------------------------------------


def _check_value(value: Any, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise InvalidRecord("record is nested too deeply")
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise InvalidRecord("record holds a non-finite number")
        return
    if isinstance(value, str):
        if render.sanitize_line(value) != value:
            raise InvalidRecord("record holds a string with an unsafe character")
        return
    if isinstance(value, list):
        for item in value:
            _check_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise InvalidRecord("record holds a non-string key")
            _check_value(k, depth + 1)
            _check_value(v, depth + 1)
        return
    raise InvalidRecord(f"record holds a {type(value).__name__}, which is not JSON")


_Check = Callable[[Any], bool]


def _str(pattern: str, max_len: int | None = None) -> _Check:
    rx = re.compile(pattern)
    return lambda v: (
        isinstance(v, str)
        and (max_len is None or len(v) <= max_len)
        and rx.fullmatch(v) is not None
    )


def _enum(*values: str) -> _Check:
    allowed = frozenset(values)
    return lambda v: isinstance(v, str) and v in allowed


def _int(minimum: int | None = None) -> _Check:
    def ok(v: Any) -> bool:  # JSON Schema "integer": 3.0 counts, true does not
        if isinstance(v, bool) or not isinstance(v, int | float):
            return False
        if isinstance(v, float) and not (v == v and abs(v) != float("inf") and v.is_integer()):
            return False
        return minimum is None or v >= minimum

    return ok


def _num(minimum: int) -> _Check:
    return lambda v: (
        isinstance(v, int | float)
        and not isinstance(v, bool)
        and v == v
        and abs(v) != float("inf")
        and v >= minimum
    )


def _bool(v: Any) -> bool:
    return isinstance(v, bool)


def _null(check: _Check) -> _Check:
    return lambda v: v is None or check(v)


def _list(item: _Check, max_items: int, *, unique: bool = False) -> _Check:
    return lambda v: (
        isinstance(v, list)
        and len(v) <= max_items
        and all(item(x) for x in v)
        and (not unique or len(set(v)) == len(v))
    )


def _counts(v: Any) -> bool:
    return isinstance(v, dict) and all(_int(0)(x) for x in v.values())


_KEY = _str(r"[A-Z][A-Z0-9_]*-[0-9]+", grammars.KEY_MAX)
_BOARD = _str(r"[a-z][a-z0-9_-]{0,63}")
_HOLDER = _str(r"[A-Za-z0-9._:/#@+=,-]{1,256}")
_LABEL = _str(r"[a-z0-9][a-z0-9_.-]{0,63}=[A-Za-z0-9._:/#@+=,-]{0,256}")
_TS_CHECK = _str(_TS.pattern)
_POS = _int(1)
_NONNEG = _int(0)

_TICKET: dict[str, _Check] = {
    "key": _KEY,
    "site": _str(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"),
    "labels": _list(_LABEL, 64),
    "requested_keys": _list(_KEY, 20, unique=True),
}
_TTY: dict[str, _Check] = {"tty": _bool}
_ERROR_CODES = (
    "internal invalid_argument not_found partial_results lower_failed rerank_failed unavailable "
    "tui_missing tool_missing tool_too_old schema_newer not_implemented refused ambiguous_key "
    "vetoed"
).split()
_RERANK_REASONS = (
    "tool_missing tool_too_old sandbox_unavailable launch_failed unreported blocked timeout "
    "session_failed artifact_missing artifact_invalid run_id_mismatch marker_mismatch "
    "keys_mismatch command_failed output_invalid deadline input_invalid"
).split()

# event -> field -> check, mirroring the branches of schemas/log.json (a test compares the field
# names with EVENT_FIELDS and the differential test compares verdicts with the schema's).
_BODY: dict[str, dict[str, _Check]] = {
    "refresh": {
        "board": _BOARD,
        "status": _enum("ok", "refresh_failed", "truncated", "disabled", "excluded"),
        "mode": _enum("full", "incremental"),
        "counts": _counts,
        "duration_ms": _NONNEG,
        "error_code": _null(_enum(*_ERROR_CODES)),
    },
    "claim": {
        **_TICKET,
        "board": _null(_BOARD),
        "holder": _null(_HOLDER),
        "renewed": _bool,
        "expires_at": _TS_CHECK,
    },
    "release": {
        **_TICKET,
        **_TTY,
        "board": _null(_BOARD),
        "holder": _null(_HOLDER),
        "failed": _bool,
        "forced": _bool,
        "reason": _enum("released", "lapsed", "pruned", "forced", "merged"),
        "consecutive_failures": _NONNEG,
    },
    "auto_skip": {**_TICKET, "failures": _POS},
    "pin": {**_TICKET, **_TTY, "pin_position": _POS, "expires_at": _null(_TS_CHECK)},
    "unpin": {**_TICKET, **_TTY},
    "move": {**_TICKET, **_TTY, "from": _POS, "to": _POS},
    "skip": {
        **_TICKET,
        **_TTY,
        "source": _enum("human", "auto"),
        "until": _null(_TS_CHECK),
        "reason_bytes": _NONNEG,
    },
    "unskip": {**_TICKET, **_TTY},
    "pin_dropped": {**_TICKET, "reason": _enum("done", "gone", "expired", "retention")},
    "rerank": {
        "board": _BOARD,
        "outcome": _enum("ok", "failed"),
        "reason": _null(_enum(*_RERANK_REASONS)),
        "run_id": _null(_str(r"[0-9a-f]{32}")),
        "duration_ms": _null(_NONNEG),
        "cost_usd": _null(_num(0)),
        "sandbox_active": _null(_bool),
        "candidates_dropped": _NONNEG,
    },
    "rerank_skipped": {
        "board": _BOARD,
        "reason": _enum(
            "unchanged",
            "min_interval",
            "daily_limit",
            "rerank_disabled",
            "no_candidates",
            "backoff",
            "max_cost",
            "max_cost_unknown",
        ),
    },
    "prune": {"counts": _counts, "dry_run": _bool},
    "hook_failed": {
        "hook": _enum(
            "post-claim", "post-release", "post-auto-skip", "post-refresh", "post-rerank"
        ),
        "attempts": _POS,
        "final": _bool,
        "exit": _null(_int()),
        "timed_out": _bool,
    },
}
_COMMON_CHECKS: dict[str, _Check] = {
    "v": lambda v: type(v) is int and v == SCHEMA_VERSION,
    "seq": lambda v: type(v) is int and 1 <= v <= MAX_SEQ,
    "ts": _TS_CHECK,
    "level": _enum(*sorted(_LEVELS)),
    "actor": _str(_ACTOR.pattern),
    "actor_source": _enum(*sorted(_SOURCES)),
    "decision_ids": _list(_str(_DECISION_ID.pattern), 16),
    "event_id": _str(_EVENT_ID.pattern),
}


def check_record(rec: Any) -> dict[str, Any]:
    """A record as ``schemas/log.json`` defines it: event, key set, every field's type, enum,
    pattern and limit, a real calendar ``ts``, and no unsafe text.

    Used for what is written and for what ``export`` prints. ``seq`` is also at most 2**53-1.
    """
    if not isinstance(rec, dict):
        raise InvalidRecord("a record is a JSON object")
    event = rec.get("event")
    if not isinstance(event, str) or event not in EVENT_FIELDS:
        raise InvalidRecord("unknown event")
    required, optional = EVENT_FIELDS[event]
    allowed = {*COMMON_REQUIRED, *COMMON_OPTIONAL, *required, *optional}
    missing = [k for k in (*COMMON_REQUIRED, *required) if k not in rec]
    if missing:
        raise InvalidRecord(f"missing field {missing[0]!r}")
    extra = [k for k in rec if k not in allowed]
    if extra:
        raise InvalidRecord("unknown field")
    body = _BODY[event]
    for name, value in rec.items():
        if name == "event":
            continue
        check = body.get(name) or _COMMON_CHECKS[name]
        if not check(value):
            raise InvalidRecord(f"field {name!r} does not match the log schema")
    try:
        _parse_ts(rec["ts"])
    except ValueError:
        raise InvalidRecord("ts is not a real UTC time") from None
    _check_value(rec, 0)
    return rec


def _parse_ts(raw: str) -> datetime:
    return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _parse_line(line: bytes) -> dict[str, Any] | None:
    """The record on one line, or ``None`` for anything else (never raises)."""
    if len(line) + 1 > MAX_RECORD_BYTES:
        return None
    try:
        text = line.decode("utf-8")
        value = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
        return check_record(value)
    except (ValueError, RecursionError):  # includes UnicodeDecodeError and InvalidRecord
        return None


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


# --- files ----------------------------------------------------------------------------------------

_O_COMMON = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0)
_UNSAFE_ERRNOS = frozenset({errno.ELOOP, errno.ENXIO, errno.EACCES, errno.EISDIR})
FILE_MODE = 0o600
DIR_MODE = 0o700


def _io_error(what: str, exc: OSError) -> TqError:
    """An OSError that says nothing about the path's safety (EMFILE, EIO, ...): not unsafe_path."""
    return TqError("internal", f"{what} cannot be opened ({exc.strerror or type(exc).__name__})")


def _open_directory(path: Path, *, create: bool, what: str = "the log directory") -> int | None:
    """A descriptor for the private state directory; ``None`` when absent and not ``create``."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    shown = render.sanitize_line(str(path), max_chars=120)
    created = False
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            return None
        os.makedirs(path.parent, exist_ok=True)
        old_umask = os.umask(0)  # born exactly 0700 whatever the caller's umask
        try:
            os.mkdir(path, DIR_MODE)
            created = True
        except FileExistsError:
            pass
        finally:
            os.umask(old_umask)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno in _UNSAFE_ERRNOS or exc.errno == errno.ENOTDIR:
                raise _unsafe(
                    f"{what} {shown} cannot be opened; it must be a real directory"
                ) from None
            raise _io_error(f"{what} {shown}", exc) from None
    except OSError as exc:
        if exc.errno in _UNSAFE_ERRNOS or exc.errno == errno.ENOTDIR:
            raise _unsafe(
                f"{what} {shown} cannot be opened ({exc.strerror or 'error'}); "
                "it must be a real directory, not a link"
            ) from None
        raise _io_error(f"{what} {shown}", exc) from None
    try:
        if created:
            os.fchmod(fd, DIR_MODE)  # the umask must not make the directory we made unusable
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise _unsafe(f"{what} is owned by another user")
        if stat.S_IMODE(st.st_mode) != DIR_MODE:
            raise _unsafe(
                f"{what} is not private (mode {stat.S_IMODE(st.st_mode):04o}); it must be mode 0700"
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _raw_open(dir_fd: int, name: str, flags: int, *, create: bool) -> int | None:
    """``open`` by name; with ``create`` a file made here is forced to 0600 despite the umask."""
    base = flags | _O_COMMON
    try:
        if create:
            for _ in range(3):  # a rival may create or delete the file between the two opens
                old_umask = os.umask(0)  # born exactly 0600: no window for a rival
                try:
                    fd = os.open(name, base | os.O_CREAT | os.O_EXCL, FILE_MODE, dir_fd=dir_fd)
                except FileExistsError:
                    try:
                        return os.open(name, base, dir_fd=dir_fd)
                    except FileNotFoundError:
                        continue
                finally:
                    os.umask(old_umask)
                try:
                    os.fchmod(fd, FILE_MODE)
                except BaseException:
                    os.close(fd)
                    raise
                return fd
            raise _unsafe(f"{name} keeps changing while it is being opened")
        return os.open(name, base, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:  # ELOOP for a link, ENXIO for a FIFO without a reader, EACCES, ...
        if exc.errno in _UNSAFE_ERRNOS:
            raise _unsafe(f"{name} cannot be opened safely ({exc.strerror or 'error'})") from None
        raise _io_error(name, exc) from None


def _open_file(dir_fd: int, name: str, flags: int, *, create: bool = False) -> int | None:
    """Open ``name`` in the directory, refusing links and anything but a private regular file.

    Returns ``None`` for a missing file when ``create`` is false.
    """
    fd = _raw_open(dir_fd, name, flags, create=create)
    if fd is None:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _unsafe(f"{name} is not a regular file")
        if st.st_uid != os.geteuid():
            raise _unsafe(f"{name} is owned by another user")
        if stat.S_IMODE(st.st_mode) != FILE_MODE:
            raise _unsafe(
                f"{name} is not private (mode {stat.S_IMODE(st.st_mode):04o}); it must be mode 0600"
            )
        if st.st_nlink != 1:
            raise _unsafe(f"{name} has more than one hard link")
        again = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if (again.st_dev, again.st_ino) != (st.st_dev, st.st_ino):
            raise _unsafe(f"{name} changed while it was being opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_log(dir_fd: int) -> int:
    fd = _open_file(dir_fd, LOG_NAME, os.O_RDWR | os.O_APPEND, create=True)
    assert fd is not None
    return fd


def _open_rotated(dir_fd: int, name: str, skipped: list[str] | None = None) -> int | None:
    """A rotated file, or ``None`` when it is gone or not a private regular file (skipped, not
    fatal; an unsafe one is named in ``skipped``). Other errors (EMFILE, EIO) are not skips."""
    try:
        return _open_file(dir_fd, name, os.O_RDONLY)
    except TqError as err:
        if err.reason != "unsafe_path":
            raise
        if skipped is not None:
            skipped.append(name)
        return None


def _rotated_indices(dir_fd: int) -> list[int]:
    """Indices ``n`` (1 to ``EFFECTIVE_KEEP_MAX``) of the ``log.jsonl.n`` files present, ascending
    (newest first); any other name is not ours: never read, rotated or removed."""
    found: list[int] = []
    prefix = LOG_NAME + "."
    for name in os.listdir(dir_fd):
        if name.startswith(prefix):
            suffix = name[len(prefix) :]
            if re.fullmatch(r"[1-9][0-9]{0,2}", suffix) and int(suffix) <= EFFECTIVE_KEEP_MAX:
                found.append(int(suffix))
    return sorted(found)


def _rotated_name(index: int) -> str:
    return f"{LOG_NAME}.{index}"


def _iter_lines(fd: int) -> Iterator[bytes]:
    """Complete lines of ``fd``, oldest first. Over-long lines are dropped without buffering them
    and a last line with no newline (a crash's partial write) is ignored."""
    buf = bytearray()
    skipping = False
    while True:
        chunk = os.read(fd, _CHUNK)
        if not chunk:
            return
        start = 0
        while True:
            nl = chunk.find(b"\n", start)
            if nl < 0:
                if not skipping:
                    buf += chunk[start:]
                    if len(buf) > MAX_RECORD_BYTES:
                        buf.clear()
                        skipping = True
                break
            if skipping:
                skipping = False
            else:
                buf += chunk[start:nl]
                if len(buf) + 1 <= MAX_RECORD_BYTES:
                    yield bytes(buf)
            buf.clear()
            start = nl + 1


def _last_seq_in(fd: int) -> int:
    """The ``seq`` of the last valid record of ``fd``; 0 for none.

    Scans backward from the end in ``CHUNK_BYTES`` chunks, carrying the partial line at a chunk's
    start into the next (earlier) chunk and dropping lines over ``MAX_RECORD_BYTES``, until a valid
    record is found or the file starts. A complete record with no trailing newline counts.
    """
    pos = os.fstat(fd).st_size
    carry = b""  # the start of the text after this window, up to its first newline
    overlong = False  # the line that began before the window is too long to be a record
    while pos > 0:
        start = max(0, pos - _CHUNK)
        data = os.pread(fd, pos - start, start)
        pos = start
        parts = (data + carry).split(b"\n")
        carry = b""
        if overlong:
            parts.pop()  # the head of the oversized line is not a record
            if not parts:
                continue  # the whole window is inside it
            overlong = False
        if start > 0:
            carry = parts.pop(0)  # it may begin before this window
            if len(carry) > MAX_RECORD_BYTES:
                carry, overlong = b"", True
        for line in reversed(parts):
            rec = _parse_line(line)
            if rec is not None:
                return int(rec["seq"])
    return 0


def _end_of_last_line(fd: int) -> int:
    """The offset just after the last newline of ``fd`` (0 for none): what a crash's partial last
    line, which no reader returns, leaves out."""
    pos = os.fstat(fd).st_size
    while pos > 0:
        start = max(0, pos - _CHUNK)
        at = os.pread(fd, pos - start, start).rfind(b"\n")
        if at >= 0:
            return start + at + 1
        pos = start
    return 0


def _reverse_lines(fd: int, should_stop: Callable[[], bool] | None = None) -> Iterator[bytes]:
    """The lines ``_iter_lines`` returns, newest (last) first.

    Reads backward in ``_CHUNK`` windows, carrying the end of a line that began before the window,
    and drops lines over ``MAX_RECORD_BYTES`` without buffering them (as ``_last_seq_in`` does).
    ``should_stop`` is asked before each window is read; when it answers true the lines end.
    """
    pos = _end_of_last_line(fd)
    first = True
    carry = b""  # the end of a line that began before the window, up to its newline
    overlong = False  # the line that began before the window is too long to be a record
    while pos > 0:
        if should_stop is not None and should_stop():
            return
        start = max(0, pos - _CHUNK)
        data = os.pread(fd, pos - start, start)
        pos = start
        parts = (data + carry).split(b"\n")
        carry = b""
        if first:
            parts.pop()  # the window ends at a newline: the text after it is empty
            first = False
        if overlong:
            parts.pop()  # the head of the oversized line is not a record
            if not parts:
                continue  # the whole window is inside it
            overlong = False
        if start > 0:
            carry = parts.pop(0)  # it may begin before this window
            if len(carry) > MAX_RECORD_BYTES:
                carry, overlong = b"", True
        yield from reversed(parts)


# --- lock -----------------------------------------------------------------------------------------


@contextmanager
def _flock(dir_fd: int, *, shared: bool, create: bool) -> Iterator[None]:
    fd = _open_file(dir_fd, LOCK_NAME, os.O_RDWR, create=create)
    if fd is None:
        yield  # nothing was ever written: there is nobody to wait for
        return
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        op = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
        while True:
            try:
                fcntl.flock(fd, op)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TqError(
                        "unavailable", "the log is locked by another process", reason="contended"
                    ) from None
                time.sleep(0.005)
        yield
    finally:
        os.close(fd)  # closing releases the flock


# --- the writer -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class LogFile:
    """The log in ``directory`` with its rotation settings."""

    directory: Path
    max_bytes: int
    keep: int

    @classmethod
    def from_config(cls, cfg: Any, directory: Path | None = None) -> LogFile:
        """From a validated ``Config`` (``log.max_bytes``, ``log.keep``)."""
        return cls(
            directory=default_directory() if directory is None else directory,
            max_bytes=parse_size(cfg.log.max_bytes),
            keep=cfg.log.keep,
        )

    @property
    def _keep(self) -> int:
        return max(0, min(self.keep, EFFECTIVE_KEEP_MAX))

    def append(
        self,
        fields: Mapping[str, Any],
        *,
        floor_seq: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Write one record and return it with its ``v``, ``seq`` and ``ts``.

        ``fields`` holds everything else (``event``, ``actor``, ``actor_source``,
        ``decision_ids`` and the event's own fields); ``seq``, ``ts`` and ``v`` are assigned here.
        ``floor_seq`` is the store's counter: the new ``seq`` is above it and above the log's last.
        The call always holds ``log.lock`` exclusively (a store's own lock is a different file).
        """
        if floor_seq < 0 or floor_seq > MAX_SEQ:
            raise ValueError("floor_seq is out of range")
        reserved = [k for k in ("v", "seq", "ts") if k in fields]
        if reserved:
            raise InvalidRecord(f"{reserved[0]!r} is assigned by the log, not by the caller")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        dir_fd = _open_directory(self.directory, create=True)
        assert dir_fd is not None
        try:
            with _flock(dir_fd, shared=False, create=True):
                return self._append_locked(dir_fd, dict(fields), floor_seq, stamp)
        finally:
            os.close(dir_fd)

    def _append_locked(
        self, dir_fd: int, fields: dict[str, Any], floor_seq: int, stamp: str
    ) -> dict[str, Any]:
        seq = max(floor_seq, self._tail_seq(dir_fd)) + 1
        if seq > MAX_SEQ:
            raise TqError("internal", "the log has used up its sequence numbers (2**53-1)")
        rec: dict[str, Any] = {"v": SCHEMA_VERSION, "seq": seq, "ts": stamp, **fields}
        check_record(rec)
        data = (
            json.dumps(rec, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
        ).encode("ascii")
        if len(data) > MAX_RECORD_BYTES:
            raise InvalidRecord(f"a record is at most {MAX_RECORD_BYTES} bytes")
        fd = _open_log(dir_fd)
        try:
            size = os.fstat(fd).st_size
            if size > 0 and size + len(data) > self.max_bytes:
                os.close(fd)
                fd = -1
                self._rotate(dir_fd)
                fd = _open_log(dir_fd)
                size = 0
            if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data  # a crash left a partial line: end it, start ours afresh
            view = memoryview(data)
            while view:  # a short write is finished, never dropped (it would tear the record)
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError("the log accepts no more bytes")
                view = view[n:]
        finally:
            if fd >= 0:
                os.close(fd)
        return rec

    def tail_seq(self) -> int:
        """The last valid ``seq`` in the log files (0 for none), read under ``log.lock``."""
        dir_fd = _open_directory(self.directory, create=True)
        assert dir_fd is not None
        try:
            with _flock(dir_fd, shared=True, create=True):
                return self._tail_seq(dir_fd)
        finally:
            os.close(dir_fd)

    def _tail_seq(self, dir_fd: int) -> int:
        """The last valid ``seq`` in the newest file that has one (unsafe rotated files skipped)."""
        names = [LOG_NAME, *(_rotated_name(i) for i in _rotated_indices(dir_fd))]
        for name in names:
            if name == LOG_NAME:
                fd = _open_file(dir_fd, name, os.O_RDONLY)
            else:
                fd = _open_rotated(dir_fd, name)
            if fd is None:
                continue
            try:
                seq = _last_seq_in(fd)
            finally:
                os.close(fd)
            if seq:
                return seq
        return 0

    def _rotate(self, dir_fd: int) -> None:
        """Shift the contiguous run ``.1``, ``.2``, ... up by one and move the log to ``.1``.

        A gap stops the shift, so a file beyond it keeps its name and nothing is overwritten. The
        oldest file of the run is unlinked only when the run already holds ``keep`` files; files
        numbered above ``keep`` (``log.keep`` was lowered) are unlinked.
        """
        keep = self._keep
        present = _rotated_indices(dir_fd)
        for index in present:
            if index > keep:
                os.unlink(_rotated_name(index), dir_fd=dir_fd)
        have = {i for i in present if i <= keep}
        top = 0
        while top + 1 in have:
            top += 1
        if keep == 0:
            os.unlink(LOG_NAME, dir_fd=dir_fd)
            return
        if top == keep:
            os.unlink(_rotated_name(top), dir_fd=dir_fd)
            top -= 1
        for index in range(top, 0, -1):
            os.rename(
                _rotated_name(index),
                _rotated_name(index + 1),
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
            )
        os.rename(LOG_NAME, _rotated_name(1), src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

    # --- reading ---

    def records(
        self,
        *,
        since: datetime | None = None,
        after_seq: int | None = None,
        skipped: list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Valid records, oldest file first, matching both filters; bad lines are skipped.

        The directory, the lock and every file are opened here, before the first record is read:
        the files together under a shared lock (so a rotation cannot reorder them), read after it
        is released. A rotated file that is not private is skipped and its name appended to
        ``skipped``. Only records with a ``seq`` above every earlier one are returned. Nothing is
        created: a missing log is an empty one. Close the iterator to release the descriptors.
        """
        return self._open(since, after_seq, skipped, as_lines=False)  # type: ignore[return-value]

    def _open(
        self,
        since: datetime | None,
        after_seq: int | None,
        skipped: list[str] | None,
        *,
        as_lines: bool,
    ) -> Iterator[Any]:
        fds = self._open_files(skipped, newest_first=False)
        if fds is None:
            return iter(())
        return _Reader(fds, since, after_seq, as_lines)

    def _open_files(self, skipped: list[str] | None, *, newest_first: bool) -> list[int] | None:
        """The descriptors of the log files, oldest file first (or newest first), opened together
        under a shared lock; ``None`` when there is no log directory."""
        dir_fd = _open_directory(self.directory, create=False)
        if dir_fd is None:
            return None
        fds: list[int] = []
        try:
            with _flock(dir_fd, shared=True, create=False):
                indices = _rotated_indices(dir_fd)  # ascending: newest rotated file first
                current = _open_file(dir_fd, LOG_NAME, os.O_RDONLY)
                if newest_first and current is not None:
                    fds.append(current)
                for index in indices if newest_first else reversed(indices):
                    fd = _open_rotated(dir_fd, _rotated_name(index), skipped)
                    if fd is not None:
                        fds.append(fd)
                if not newest_first and current is not None:
                    fds.append(current)
        except BaseException:
            for fd in fds:
                os.close(fd)
            raise
        finally:
            os.close(dir_fd)
        return fds

    def records_newest_first(
        self,
        *,
        containing: bytes | None = None,
        skipped: list[str] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> _ReverseReader:
        """Valid records, the newest file first and each file from its end, so a caller that wants
        the last few of a kind stops reading early. Close the iterator to release the files.

        ``containing`` skips, before it is parsed, every line that does not hold those bytes (the
        compact ASCII JSON ``append`` writes, so a key is found as ``b'"AB-1"'``; a line written
        by hand in another spacing or escaping is not seen).

        ``records`` keeps a record only when its ``seq`` is above every earlier one. Read backward
        that holds exactly when each record has a ``seq`` below the one read before it; the first
        one that has not raises ``OutOfOrder``, and the caller falls back to ``records``.

        ``should_stop`` is asked before every window of the file is read (so a key with no
        match cannot keep a quitting caller waiting for the whole log); when it answers true the
        iteration simply ends, and the caller asks it again to tell that from the end of the log.
        """
        fds = self._open_files(skipped, newest_first=True)
        return _ReverseReader(fds or [], containing, should_stop)


class OutOfOrder(Exception):
    """A newest-first read met a record whose ``seq`` is not below the one read before it."""


class _ReverseReader:
    """The records of already opened files, newest first; owns the descriptors."""

    def __init__(
        self, fds: list[int], containing: bytes | None, should_stop: Callable[[], bool] | None
    ) -> None:
        self._fds = fds
        self._gen: Generator[dict[str, Any]] = self._read(containing, should_stop)

    def __iter__(self) -> _ReverseReader:
        return self

    def __next__(self) -> dict[str, Any]:
        try:
            return next(self._gen)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._gen.close()
        fds, self._fds = self._fds, []
        for fd in fds:
            os.close(fd)

    def __del__(self) -> None:
        self.close()

    def _read(
        self, containing: bytes | None, should_stop: Callable[[], bool] | None
    ) -> Generator[dict[str, Any]]:
        previous: int | None = None
        for fd in list(self._fds):
            if should_stop is not None and should_stop():
                return
            for line in _reverse_lines(fd, should_stop):
                if containing is not None and containing not in line:
                    continue
                rec = _parse_line(line)
                if rec is None:
                    continue
                if previous is not None and rec["seq"] >= previous:
                    raise OutOfOrder
                previous = rec["seq"]
                yield rec


class _Reader:
    """The records of already opened files; owns the descriptors until exhausted or closed."""

    def __init__(
        self, fds: list[int], since: datetime | None, after_seq: int | None, as_lines: bool
    ) -> None:
        self._fds = fds
        self._as_lines = as_lines
        self._gen: Generator[dict[str, Any]] = self._read(since, after_seq)

    def __iter__(self) -> _Reader:
        return self

    def __next__(self) -> Any:
        try:
            rec = next(self._gen)
            if not self._as_lines:
                return rec
            return json.dumps(rec, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._gen.close()
        fds, self._fds = self._fds, []
        for fd in fds:
            os.close(fd)

    def __del__(self) -> None:
        self.close()

    def _read(self, since: datetime | None, after_seq: int | None) -> Generator[dict[str, Any]]:
        last = 0
        for fd in list(self._fds):
            for line in _iter_lines(fd):
                rec = _parse_line(line)
                if rec is None or rec["seq"] <= last:
                    continue
                last = rec["seq"]
                if after_seq is not None and rec["seq"] <= after_seq:
                    continue
                if since is not None and _ts_of(rec) < since:
                    continue
                yield rec


def _ts_of(rec: Mapping[str, Any]) -> datetime:
    return _parse_ts(rec["ts"])  # check_record has already proven it parses


# --- export ---------------------------------------------------------------------------------------

_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
    r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RELATIVE = re.compile(r"([0-9]+)[mhdw]")


def parse_since(raw: str, now: datetime | None = None) -> datetime:
    """``export --since``: RFC 3339, a date (midnight UTC) or ``<n>m|h|d|w`` before ``now``.

    Anything else exits 2 ``invalid_argument``.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    expected = "an RFC 3339 time, a date (YYYY-MM-DD) or a duration like 90m, 12h, 7d or 2w"
    try:
        rel = _RELATIVE.fullmatch(raw)
        if rel is not None:
            if int(rel.group(1)) > 999999:  # the same answer as 999999d, not the generic one
                shown = render.sanitize_line(raw, max_chars=40)
                raise TqError(
                    "invalid_argument",
                    f"--since must be at most 100 years (3153600000s), got '{shown}'",
                )
            # leading zeros are not part of the value (the grammar caps the digit count)
            canonical = f"{int(rel.group(1))}{raw[-1]}"
            return current - grammars.parse_duration(canonical, "--since")
        if _DATE.fullmatch(raw):
            return datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=UTC)
        if _RFC3339.fullmatch(raw):
            fixed = raw.replace("t", "T").replace("z", "Z")
            if "." in fixed:  # fromisoformat accepts up to 6 digits
                head, rest = fixed.split(".", 1)
                digits = re.match(r"[0-9]+", rest)
                assert digits is not None
                fixed = head + "." + digits.group(0)[:6] + rest[len(digits.group(0)) :]
            parsed = datetime.fromisoformat(fixed)
            return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    shown = render.sanitize_line(raw if isinstance(raw, str) else "", max_chars=40)
    raise TqError("invalid_argument", f"--since must be {expected}, got '{shown}'")


def export_lines(
    log: LogFile,
    *,
    since: datetime | None = None,
    after_seq: int | None = None,
    skipped: list[str] | None = None,
) -> Iterator[str]:
    """The records as compact ASCII JSON lines, each ending in a newline (re-serialized, so no raw
    byte is echoed).

    Everything is opened before this returns (so errors come before any output); the lines are
    produced one at a time and ``close()`` on the result releases the files. Names of rotated files
    skipped as unsafe are added to ``skipped``.
    """
    return log._open(since, after_seq, skipped, as_lines=True)  # type: ignore[return-value]
