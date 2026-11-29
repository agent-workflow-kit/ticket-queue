"""``log.jsonl``: the append-only operational log, its rotation and the ``export`` reader.

One JSON object per line (``schemas/log.json``). Rules (docs/interface.md, Audit and log):

- A record is written with one ``write`` call on an ``O_APPEND`` descriptor opened by path inside
  every ``append`` (never kept open), with ``O_NOFOLLOW`` and the opened inode compared with the
  path's, so a rotation by another process is seen and a swapped path is refused.
- ``seq`` is one more than the larger of the caller's stored counter (``floor_seq``) and the last
  valid ``seq`` in the tail of the log, read under the same lock as the append. A line whose change
  was rolled back therefore keeps its ``seq`` unique and file order equals ``seq`` order.
- Rotation (by ``log.max_bytes``, keeping ``log.keep`` files named ``log.jsonl.1`` newest to
  ``log.jsonl.<keep>`` oldest) happens inside the same locked call, before the new line is written.
- The file is mode 0600 in a 0700 directory. Nothing here takes ticket text: a string with an
  unsafe character is refused, never repaired. Readers skip every line that is not a valid record
  (a crash can leave a partial last line; the next append starts on a fresh line).

The lock is a private ``log.lock`` file next to the log. A caller that already holds the store's
write lock passes ``lock=False``.

TODO(#11): the private state directory and the store's seq counter and write lock belong to the
store; ``default_directory`` and the ``log.lock`` file are the minimal stand-ins until it lands.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import grammars, render
from .exitcodes import TqError

LOG_NAME = "log.jsonl"
LOCK_NAME = "log.lock"
SCHEMA_VERSION = 1

MAX_RECORD_BYTES = 16 * 1024  # one line, newline included
MAX_DEPTH = 6
MAX_SEQ = 2**53 - 1  # the largest integer every JSON reader keeps exactly
EFFECTIVE_KEEP_MAX = 200  # config allows more; rotated files beyond this many are never kept
TAIL_BYTES = 64 * 1024  # how far from the end of a file the last seq is looked for
LOCK_WAIT_S = 10.0
_CHUNK = 64 * 1024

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
    """``$XDG_STATE_HOME/ticket-queue`` (absolute), else ``~/.local/state/ticket-queue``."""
    environ = os.environ if env is None else env
    xdg = environ.get("XDG_STATE_HOME", "")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = environ.get("HOME") or os.path.expanduser("~")
        base = Path(home) / ".local" / "state"
    return base / "ticket-queue"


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


def check_record(rec: Any) -> dict[str, Any]:
    """The frame of ``schemas/log.json``: event, key set, common fields and unsafe text.

    Per-field shapes of the event bodies are the writer's (and the schema test's) business; this is
    the gate for what is written and what ``export`` prints.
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
    seq = rec["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or not 1 <= seq <= MAX_SEQ:
        raise InvalidRecord("seq is not an integer from 1 to 2**53-1")
    if rec.get("v", SCHEMA_VERSION) != SCHEMA_VERSION or isinstance(rec.get("v"), bool):
        raise InvalidRecord("unsupported record version")
    if not isinstance(rec["ts"], str) or _TS.fullmatch(rec["ts"]) is None:
        raise InvalidRecord("ts is not UTC ISO 8601 to the second")
    if not isinstance(rec["actor"], str) or _ACTOR.fullmatch(rec["actor"]) is None:
        raise InvalidRecord("actor does not match the actor grammar")
    if rec["actor_source"] not in _SOURCES:
        raise InvalidRecord("unknown actor_source")
    if "level" in rec and rec["level"] not in _LEVELS:
        raise InvalidRecord("unknown level")
    ids = rec["decision_ids"]
    if not isinstance(ids, list) or len(ids) > 16:
        raise InvalidRecord("decision_ids is not a list of at most 16")
    for item in ids:
        if not isinstance(item, str) or _DECISION_ID.fullmatch(item) is None:
            raise InvalidRecord("a decision id does not match its grammar")
    if "event_id" in rec and (
        not isinstance(rec["event_id"], str) or _EVENT_ID.fullmatch(rec["event_id"]) is None
    ):
        raise InvalidRecord("event_id does not match its grammar")
    _check_value(rec, 0)
    return rec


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


def _open_directory(path: Path, *, create: bool) -> int | None:
    """A descriptor for the private state directory; ``None`` when absent and not ``create``."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            return None
        os.makedirs(path.parent, exist_ok=True)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        fd = _open_directory_checked(path, flags)
    except OSError as exc:
        raise _unsafe(
            f"the log directory {render.sanitize_line(str(path), max_chars=120)} "
            f"cannot be opened ({exc.strerror or type(exc).__name__}); "
            "it must be a real directory, not a link"
        ) from None
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise _unsafe("the log directory is owned by another user")
        if st.st_mode & 0o077:
            raise _unsafe(
                f"the log directory is accessible to group or others "
                f"(mode {stat.S_IMODE(st.st_mode):04o}); it must be mode 0700"
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_directory_checked(path: Path, flags: int) -> int:
    try:
        return os.open(path, flags)
    except OSError:
        raise _unsafe("the log directory cannot be opened; it must be a real directory") from None


def _open_file(dir_fd: int, name: str, flags: int, *, create: bool = False) -> int | None:
    """Open ``name`` in the directory, refusing links and anything but a private regular file.

    Returns ``None`` for a missing file when ``create`` is false.
    """
    mode_flags = flags | _O_COMMON | (os.O_CREAT if create else 0)
    try:
        fd = os.open(name, mode_flags, 0o600, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:  # ELOOP for a link, ENXIO for a FIFO without a reader, ...
        raise _unsafe(f"{name} cannot be opened safely ({exc.strerror or 'error'})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _unsafe(f"{name} is not a regular file")
        if st.st_uid != os.geteuid():
            raise _unsafe(f"{name} is owned by another user")
        if st.st_mode & 0o077:
            raise _unsafe(
                f"{name} is accessible to group or others (mode "
                f"{stat.S_IMODE(st.st_mode):04o}); it must be mode 0600"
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


def _rotated_indices(dir_fd: int) -> list[int]:
    """Indices ``n`` of the ``log.jsonl.n`` files present, ascending (newest first)."""
    found: list[int] = []
    prefix = LOG_NAME + "."
    for name in os.listdir(dir_fd):
        if name.startswith(prefix):
            suffix = name[len(prefix) :]
            if re.fullmatch(r"[1-9][0-9]{0,9}", suffix):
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
    """The ``seq`` of the last valid record in the last ``TAIL_BYTES`` of ``fd``; 0 for none."""
    size = os.fstat(fd).st_size
    if size == 0:
        return 0
    start = max(0, size - TAIL_BYTES)
    data = os.pread(fd, size - start, start)
    lines = data.split(b"\n")
    lines.pop()  # the text after the last newline: empty, or a partial write
    if start > 0 and lines:
        lines.pop(0)  # it may begin mid-line
    for line in reversed(lines):
        rec = _parse_line(line)
        if rec is not None:
            return int(rec["seq"])
    return 0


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
        lock: bool = True,
    ) -> dict[str, Any]:
        """Write one record and return it with its ``v``, ``seq`` and ``ts``.

        ``fields`` holds everything else (``event``, ``actor``, ``actor_source``,
        ``decision_ids`` and the event's own fields); ``seq``, ``ts`` and ``v`` are assigned here.
        ``floor_seq`` is the store's counter: the new ``seq`` is above it and above the log's tail.
        With ``lock=False`` the caller already holds an exclusive lock around the call.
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
            with _flock(dir_fd, shared=False, create=True) if lock else _no_lock():
                return self._append_locked(dir_fd, dict(fields), floor_seq, stamp)
        finally:
            os.close(dir_fd)

    def _append_locked(
        self, dir_fd: int, fields: dict[str, Any], floor_seq: int, stamp: str
    ) -> dict[str, Any]:
        seq = max(floor_seq, self._tail_seq(dir_fd)) + 1
        if seq > MAX_SEQ:
            raise ValueError("seq overflow")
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
            written = os.write(fd, data)
            if written != len(data):
                raise OSError("short write to the log")
        finally:
            if fd >= 0:
                os.close(fd)
        return rec

    def _tail_seq(self, dir_fd: int) -> int:
        """The last valid ``seq`` in the newest file that has one."""
        names = [LOG_NAME, *(_rotated_name(i) for i in _rotated_indices(dir_fd))]
        for name in names:
            fd = _open_file(dir_fd, name, os.O_RDONLY)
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
        keep = self._keep
        for index in reversed(_rotated_indices(dir_fd)):
            if index + 1 > keep:
                os.unlink(_rotated_name(index), dir_fd=dir_fd)
            else:
                os.rename(
                    _rotated_name(index),
                    _rotated_name(index + 1),
                    src_dir_fd=dir_fd,
                    dst_dir_fd=dir_fd,
                )
        if keep >= 1:
            os.rename(LOG_NAME, _rotated_name(1), src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.unlink(LOG_NAME, dir_fd=dir_fd)

    # --- reading ---

    def records(
        self, *, since: datetime | None = None, after_seq: int | None = None
    ) -> Iterator[dict[str, Any]]:
        """Valid records, oldest file first, matching both filters; bad lines are skipped.

        The files are opened together under a shared lock (so a rotation cannot reorder them) and
        read after it is released. Nothing is created: a missing log is an empty one.
        """
        dir_fd = _open_directory(self.directory, create=False)
        if dir_fd is None:
            return
        fds: list[int] = []
        try:
            with _flock(dir_fd, shared=True, create=False):
                indices = [i for i in _rotated_indices(dir_fd) if i <= EFFECTIVE_KEEP_MAX]
                for index in reversed(indices):
                    fd = _open_rotated(dir_fd, _rotated_name(index))
                    if fd is not None:
                        fds.append(fd)
                current = _open_file(dir_fd, LOG_NAME, os.O_RDONLY)
                if current is not None:
                    fds.append(current)
        except BaseException:
            for fd in fds:
                os.close(fd)
            os.close(dir_fd)
            raise
        os.close(dir_fd)
        try:
            for fd in fds:
                for line in _iter_lines(fd):
                    rec = _parse_line(line)
                    if rec is None:
                        continue
                    if after_seq is not None and rec["seq"] <= after_seq:
                        continue
                    if since is not None and _ts_of(rec) < since:
                        continue
                    yield rec
        finally:
            for fd in fds:
                os.close(fd)


def _open_rotated(dir_fd: int, name: str) -> int | None:
    """A rotated file, or ``None`` when it is not a private regular file (skipped, not fatal)."""
    try:
        return _open_file(dir_fd, name, os.O_RDONLY)
    except TqError:
        return None


@contextmanager
def _no_lock() -> Iterator[None]:
    yield


def _ts_of(rec: Mapping[str, Any]) -> datetime:
    return datetime.strptime(rec["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


# --- export ---------------------------------------------------------------------------------------

_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
    r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RELATIVE = re.compile(r"[0-9]{1,6}[mhdw]")


def parse_since(raw: str, now: datetime | None = None) -> datetime:
    """``export --since``: RFC 3339, a date (midnight UTC) or ``<n>m|h|d|w`` before ``now``.

    Anything else exits 2 ``invalid_argument``.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    expected = "an RFC 3339 time, a date (YYYY-MM-DD) or a duration like 90m, 12h, 7d or 2w"
    try:
        if _RELATIVE.fullmatch(raw):
            return current - grammars.parse_duration(raw, "--since")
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
    log: LogFile, *, since: datetime | None = None, after_seq: int | None = None
) -> Iterator[str]:
    """The records as compact ASCII JSON lines (each re-serialized, so no raw byte is echoed)."""
    for rec in log.records(since=since, after_seq=after_seq):
        yield json.dumps(rec, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
