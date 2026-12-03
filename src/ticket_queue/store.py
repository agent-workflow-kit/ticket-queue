"""The private SQLite store: state directory, migrations, transactions, the seq counter.

Stage 1 (docs/interface.md: Store, Files, Concurrency, Upgrades; docs/design.md: Data model).

- The state directory is mode 0700 and ``state.db`` mode 0600, both owned by the user, no links
  (the checks are ``logs._open_directory`` and ``logs._open_file``). A looser mode, another owner,
  a link, a hard link or a non-regular file is refused (exit 2 ``unsafe_path``), never corrected.
  The SQLite sidecars (``-wal``, ``-shm``, ``-journal``) are checked the same way before and after
  the connection opens; SQLite creates them with the database's own mode.
- ``PRAGMA user_version`` is the schema version and ``application_id`` marks the file as ours.
  Migrations are forward-only and additive, each version one ``BEGIN IMMEDIATE`` transaction (every
  step and the version bump commit together or not at all); a store of a newer version is refused
  untouched (exit 12 ``schema_newer``). A file that is not a store of ours, or that SQLite cannot
  read, exits 12 ``unavailable`` with a hint; the message never carries file content.
- ``Store.read()`` is one read transaction (one WAL snapshot per read command, never blocked by a
  writer); ``Store.write()`` is ``BEGIN IMMEDIATE`` with a 5 second busy timeout, exit 12
  ``unavailable``/``contended`` when the wait runs out. No ticketctl or claude-session call may be
  made inside ``write()`` (docs/design.md, Concurrency).
- ``Store.now`` is the one clock reading of a command.
- The ``seq`` meta row is the counter shared by ``log.jsonl`` records and outbox events.

Lock order: the store's write lock first, then ``log.lock`` inside it (``Tx.append_log``) for one
append. ``log.lock`` is never held while waiting for the store, so the two cannot deadlock.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import logs, model, render, statedir
from .exitcodes import TqError

DB_NAME = "state.db"
SIDECARS = ("-wal", "-shm", "-journal")
APPLICATION_ID = 0x54514442  # "TQDB"
DEFAULT_BUSY_TIMEOUT_MS = 5000
META_SEQ = "seq"
META_HIDDEN_HASH = "hidden.hash"  # hash of the normalized hidden.* lists (housekeeping sweep)

_monotonic = time.monotonic  # the clock and the sleep of the connection wait (tests replace them)
_sleep = time.sleep

Step = str | Callable[[sqlite3.Connection], None]

_V1: tuple[str, ...] = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"INSERT INTO meta(key, value) VALUES ('{META_SEQ}', '0')",
    """CREATE TABLE tickets (
        site TEXT NOT NULL, key TEXT NOT NULL,
        ticket_json TEXT NOT NULL, description TEXT, description_read_at TEXT,
        degraded INTEGER NOT NULL DEFAULT 0, read_at TEXT NOT NULL,
        gone_at TEXT, hidden_at TEXT, state_since TEXT,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, updated_remote TEXT,
        PRIMARY KEY (site, key))""",
    """CREATE TABLE board_members (
        site TEXT NOT NULL, key TEXT NOT NULL, board TEXT NOT NULL,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
        PRIMARY KEY (site, key, board))""",
    "CREATE INDEX board_members_board ON board_members (board)",
    """CREATE TABLE aliases (
        site TEXT NOT NULL, alias_key TEXT NOT NULL, key TEXT NOT NULL,
        PRIMARY KEY (site, alias_key))""",
    "CREATE INDEX aliases_key ON aliases (site, key)",
    """CREATE TABLE accounts (
        site TEXT NOT NULL, account_id TEXT NOT NULL, display_name TEXT, fetched_at TEXT NOT NULL,
        PRIMARY KEY (site, account_id))""",
    """CREATE TABLE boards (
        name TEXT PRIMARY KEY, source_hash TEXT, last_refresh_at TEXT, last_full_at TEXT,
        last_notified_at TEXT, watermark TEXT, status TEXT, status_since TEXT, error_json TEXT,
        retry_after TEXT, truncated INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE claims (
        site TEXT NOT NULL, key TEXT NOT NULL, claimed_key TEXT, holder TEXT,
        labels_json TEXT NOT NULL DEFAULT '[]',
        claimed_at TEXT NOT NULL, renewed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        ttl_s INTEGER NOT NULL, last_state TEXT,
        PRIMARY KEY (site, key))""",
    """CREATE TABLE ticket_state (
        site TEXT NOT NULL, key TEXT NOT NULL,
        consecutive_failures INTEGER NOT NULL DEFAULT 0, last_failure_at TEXT,
        PRIMARY KEY (site, key))""",
    """CREATE TABLE pins (
        site TEXT NOT NULL, key TEXT NOT NULL, pin_position INTEGER NOT NULL,
        created_at TEXT NOT NULL, expires_at TEXT,
        PRIMARY KEY (site, key))""",
    """CREATE TABLE skips (
        site TEXT NOT NULL, key TEXT NOT NULL, source TEXT NOT NULL, reason TEXT,
        "until" TEXT, created_at TEXT NOT NULL, actor TEXT,
        PRIMARY KEY (site, key))""",
    """CREATE TABLE rerank_results (
        board TEXT NOT NULL, input_hash TEXT NOT NULL, run_id TEXT, result_json TEXT NOT NULL,
        validated_at TEXT, sandbox_active INTEGER, duration_ms INTEGER, cost_usd REAL,
        expires_at TEXT,
        PRIMARY KEY (board, input_hash))""",
    """CREATE TABLE rerank_runs (
        day TEXT PRIMARY KEY, started INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE events (
        event_id TEXT NOT NULL, seq INTEGER NOT NULL, hook TEXT NOT NULL,
        entry_cmd_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, lease_until TEXT,
        delivered_at TEXT,
        PRIMARY KEY (event_id, entry_cmd_sha256))""",
    "CREATE INDEX events_seq ON events (seq)",
    "CREATE INDEX events_undelivered ON events (seq) WHERE delivered_at IS NULL",
    """CREATE TABLE leases (
        object TEXT PRIMARY KEY, holder_pid INTEGER NOT NULL, holder_start TEXT NOT NULL,
        expires_at TEXT NOT NULL)""",
)

# Forward-only and additive: a version is never edited once released; add a new one.
# v2 (leases, issue #13): the holder's random token (the compare-and-swap key) and the last beat.
_V2: tuple[str, ...] = (
    "ALTER TABLE leases ADD COLUMN token TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE leases ADD COLUMN heartbeat_at TEXT",
)

MIGRATIONS: tuple[tuple[int, tuple[Step, ...]], ...] = ((1, _V1), (2, _V2))
SCHEMA_VERSION = len(MIGRATIONS)

# SQLite primary result codes (the low byte of ``sqlite_errorcode``)
_BUSY = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED
_UNREADABLE = frozenset({10, 11, 14, 26})  # IOERR, CORRUPT, CANTOPEN, NOTADB


def format_ts(moment: datetime) -> str:
    """The stored form of a time: RFC 3339 UTC to the second (sorts as text)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _unsafe(message: str) -> TqError:
    return logs._unsafe(message)


def _unreadable(directory: Path) -> TqError:
    shown = render.sanitize_line(str(directory / DB_NAME), max_chars=200)
    return TqError(
        "unavailable",
        f"the store {shown} cannot be read. Hint: it may be damaged or not a ticket-queue store; "
        "move it aside (or restore a backup) and run `ticket-queue refresh` to rebuild it",
    )


def _translate(exc: sqlite3.Error, directory: Path) -> TqError | None:
    """The exit-code form of a SQLite failure, or ``None`` for one that is a bug (re-raised)."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return None
    primary = code & 0xFF
    if primary in _BUSY:
        return TqError(
            "unavailable",
            "the store is busy: another ticket-queue process holds the write lock; retry",
            reason="contended",
        )
    if primary in _UNREADABLE:
        return _unreadable(directory)
    return None


def _check_sidecars(dir_fd: int) -> None:
    for suffix in SIDECARS:
        name = DB_NAME + suffix
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if st.st_nlink == 0:
            # The last connection to close deletes -wal and -shm; a stat by name that loses the
            # race with that unlink returns the inode with no link left (issue #106). It has no
            # name, so it is absent (and cannot be linked to); a file created in its place is
            # checked by the open's closing pass. Only the sidecars: state.db is never deleted.
            continue
        if not stat.S_ISREG(st.st_mode):
            raise _unsafe(f"{name} is not a regular file")
        if st.st_uid != os.geteuid():
            raise _unsafe(f"{name} is owned by another user")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise _unsafe(f"{name} is not private (mode {stat.S_IMODE(st.st_mode):04o})")
        if st.st_nlink != 1:
            raise _unsafe(f"{name} has more than one hard link")


def _recheck(directory: Path, dir_fd: int, file_fd: int) -> None:
    """The path still names the descriptors that were checked (no swap, no link, no extra name)."""
    try:
        now = os.stat(DB_NAME, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise _unsafe(f"{DB_NAME} changed while it was being opened") from None
    held = os.fstat(file_fd)
    if (
        stat.S_ISLNK(now.st_mode)
        or (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino)
        or now.st_nlink != 1
    ):
        raise _unsafe(f"{DB_NAME} changed while it was being opened")
    top = os.stat(directory, follow_symlinks=False)
    held_dir = os.fstat(dir_fd)
    if stat.S_ISLNK(top.st_mode) or (top.st_dev, top.st_ino) != (held_dir.st_dev, held_dir.st_ino):
        raise _unsafe("the state directory changed while it was being opened")


# POSIX locks belong to the process, not to the descriptor: closing ANY descriptor on a file
# drops every lock this process holds on it, including the ones SQLite holds for another open
# Store (a later process closing its store would then think it is alone and delete the WAL).
# So one descriptor per state.db inode is shared by all Stores of the process and closed only
# with the last reference. A forked child inherits these descriptors but not the locks, so its
# closing its copies cannot drop the parent's locks.
@dataclass
class _Held:
    fd: int
    refs: int = 1
    extra_fds: list[int] = field(default_factory=list)  # opened in a replacement race; same close
    conns: list[sqlite3.Connection] = field(default_factory=list)  # failed to close; see _finish


_HELD: dict[tuple[int, int], _Held] = {}
_HELD_LOCK = threading.Lock()
# Releases a ``__del__`` could not apply because the registry lock was busy (GC can run inside the
# critical section, on the thread that holds the lock): drained by the next acquire or release.
_PENDING_RELEASE: list[tuple[tuple[int, int], sqlite3.Connection | None]] = []


def _reset_lock_in_child() -> None:
    global _HELD_LOCK
    _HELD_LOCK = threading.Lock()  # another thread may have held it at fork time


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_lock_in_child)


def _check_private(st: os.stat_result) -> None:
    """The checks ``logs._open_file`` applies to a file it opens (same errors)."""
    name = DB_NAME
    if not stat.S_ISREG(st.st_mode):
        raise _unsafe(f"{name} is not a regular file")
    if st.st_uid != os.geteuid():
        raise _unsafe(f"{name} is owned by another user")
    if stat.S_IMODE(st.st_mode) != logs.FILE_MODE:
        raise _unsafe(
            f"{name} is not private (mode {stat.S_IMODE(st.st_mode):04o}); it must be mode 0600"
        )
    if st.st_nlink != 1:
        raise _unsafe(f"{name} has more than one hard link")


def _acquire(dir_fd: int) -> tuple[tuple[int, int], int]:
    """A reference to the process's descriptor on state.db: ``(key, fd)``."""
    with _HELD_LOCK:
        _drain()
        try:
            st = os.stat(DB_NAME, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            held = _HELD.get((st.st_dev, st.st_ino))
            if held is not None:
                _check_private(st)
                held.refs += 1
                return (st.st_dev, st.st_ino), held.fd
        fd = logs._open_file(dir_fd, DB_NAME, os.O_RDWR, create=True)
        assert fd is not None
        try:
            opened = os.fstat(fd)
        except BaseException:
            os.close(fd)
            raise
        key = (opened.st_dev, opened.st_ino)
        held = _HELD.get(key)
        if held is None:
            _HELD[key] = _Held(fd)
            return key, fd
        # the file was replaced in a race: never close a descriptor early
        held.refs += 1
        held.extra_fds.append(fd)
        return key, held.fd


def _drain() -> None:
    """Apply the releases ``__del__`` deferred; the caller holds ``_HELD_LOCK``."""
    while True:
        try:
            key, conn = _PENDING_RELEASE.pop()
        except IndexError:
            return
        _apply(key, conn)


def _apply(key: tuple[int, int], conn: sqlite3.Connection | None) -> None:
    held = _HELD[key]
    if conn is not None:
        held.conns.append(conn)
    held.refs -= 1
    if held.refs == 0:
        _finish(key, held)


def _finish(key: tuple[int, int], held: _Held) -> None:
    """The last reference is gone: close the connections, then the descriptors."""
    left = []
    for conn in held.conns:
        try:
            conn.close()
        except sqlite3.Error:
            left.append(conn)  # e.g. opened on another thread
    held.conns = left
    if left:
        # Leaking a descriptor is safe, dropping a lock is not: while a connection is still open
        # no descriptor on the file is closed. The entry stays (refs 0) and is reused or retried.
        return
    del _HELD[key]
    for fd in (held.fd, *held.extra_fds):
        os.close(fd)


def _release(
    key: tuple[int, int], conn: sqlite3.Connection | None = None, *, blocking: bool = True
) -> None:
    """Drop one reference; ``conn`` is a connection that failed to close and moves to the entry.

    ``__del__`` passes ``blocking=False``: it may run (via GC) on a thread that already holds the
    lock, so it defers instead of waiting.
    """
    if not _HELD_LOCK.acquire(blocking):
        _PENDING_RELEASE.append((key, conn))
        return
    try:
        _drain()
        _apply(key, conn)
    finally:
        _HELD_LOCK.release()


def _release_after_close(
    key: tuple[int, int], conn: sqlite3.Connection | None, *, blocking: bool = True
) -> None:
    """Close ``conn`` then drop the reference; a connection that will not close is kept."""
    failed = None
    try:
        if conn is not None:
            conn.close()
    except BaseException:
        failed = conn  # the registry keeps it open-safe: its descriptor is not closed under it
        raise
    finally:
        _release(key, failed, blocking=blocking)


class Tx:
    """A write transaction (``BEGIN IMMEDIATE``): the connection and the counter helpers."""

    def __init__(self, store: Store, conn: sqlite3.Connection) -> None:
        self.store = store
        self.conn = conn

    def get_meta(self, key: str) -> str | None:
        return get_meta(self.conn, key)

    def set_meta(self, key: str, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("meta values are text")
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _counter(self) -> int:
        """The stored counter; a value that is not a number (damaged) counts as 0, and the log's
        tail keeps ``next_seq`` and ``append_log`` above every number already used (D-35)."""
        try:
            return int(self.get_meta(META_SEQ) or 0)
        except ValueError:
            return 0

    def next_seq(self) -> int:
        """Allocate the next number of the counter shared by the log and the outbox events.

        It is above the counter and above the log's tail (one short ``log.lock`` hold, taken inside
        the store lock like ``append_log``), so an orphan log line's number is never reused.
        """
        # never at or below the log's tail: an orphan line (a rolled-back append) keeps its number
        tail = logs.LogFile(self.store.directory, 0, 0).tail_seq()
        value = max(self._counter(), tail) + 1
        self.set_meta(META_SEQ, str(value))
        return value

    def append_log(self, log: logs.LogFile, fields: dict[str, Any]) -> dict[str, Any]:
        """Append one ``log.jsonl`` record whose ``seq`` is above the counter, and advance it.

        Call it inside the write transaction (the store lock is already held; ``append`` takes
        ``log.lock`` for its own span). A rollback after it leaves an orphan line whose ``seq`` is
        never reused: the log's tail scan covers the counter that the rollback undid.
        """
        if Path(os.path.abspath(log.directory)) != self.store.directory:
            raise ValueError("the log is not in the store's state directory")
        floor = self._counter()
        record = log.append(fields, floor_seq=floor)
        self.set_meta(META_SEQ, str(max(floor, int(record["seq"]))))
        return record


def exists(directory: Path | None = None) -> bool:
    """True when the state database file exists (nothing is created or opened)."""
    return os.path.lexists(Path(os.path.abspath(directory or statedir.state_directory())) / DB_NAME)


class Store:
    """An open store: one connection, one ``now``, read and write transactions."""

    def __init__(
        self, directory: Path, conn: sqlite3.Connection, now: datetime, key: tuple[int, int]
    ) -> None:
        self.directory = directory
        self._conn: sqlite3.Connection | None = conn
        self._key: tuple[int, int] | None = key  # the shared descriptor (see ``_HELD``)
        self.now = now
        self._active = False

    # -- opening ------------------------------------------------------------------------------

    @classmethod
    def open(
        cls,
        directory: Path | None = None,
        *,
        now: datetime | None = None,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> Store:
        """Create (private) or open the store and bring it to the current schema version."""
        if now is None:
            now = datetime.now(UTC)
        elif now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        directory = Path(os.path.abspath(directory or statedir.state_directory()))
        dir_fd = logs._open_directory(directory, create=True, what="the state directory")
        assert dir_fd is not None
        key: tuple[int, int] | None = None
        conn: sqlite3.Connection | None = None
        try:
            _check_sidecars(dir_fd)
            # No state.db descriptor is closed while any Store on it is open (see ``_HELD``).
            key, file_fd = _acquire(dir_fd)
            # the checked inode cannot be recycled while file_fd is open
            try:
                conn = sqlite3.connect(
                    directory / DB_NAME,
                    timeout=busy_timeout_ms / 1000,
                    isolation_level=None,
                    check_same_thread=True,
                )
                conn.text_factory = model.tolerant_text
                # SQLite opens by path: before it writes anything, the file it opened must be
                # the one just checked
                _recheck(directory, dir_fd, file_fd)
                _prepare_retrying(conn, directory, busy_timeout_ms)
                _recheck(directory, dir_fd, file_fd)
                _check_sidecars(dir_fd)
            except sqlite3.Error as exc:
                translated = _translate(exc, directory)
                if translated is None:
                    raise
                raise translated from None
        except BaseException:
            if key is not None:
                _release_after_close(key, conn)
            raise
        finally:
            os.close(dir_fd)  # no SQLite file is opened through the directory descriptor
        assert key is not None
        return cls(directory, conn, now, key)

    def close(self, *, _blocking: bool = True) -> None:
        conn, self._conn = self._conn, None
        key, self._key = self._key, None
        if key is not None:
            _release_after_close(key, conn, blocking=_blocking)

    def __del__(self) -> None:
        # a Store dropped without close(): still close the connection before the descriptor
        if getattr(self, "_key", None) is not None:
            self.close(_blocking=False)  # GC may run while this thread holds the registry lock

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- transactions -------------------------------------------------------------------------

    @contextmanager
    def _transaction(self, begin: str, write: bool) -> Iterator[sqlite3.Connection]:
        conn = self._conn
        if conn is None:
            raise RuntimeError("the store is closed")
        if self._active:
            raise RuntimeError("transactions do not nest")
        self._active = True
        try:
            try:
                conn.execute(begin)
                if not write:
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()  # the snapshot
                yield conn
                if write:
                    conn.execute("COMMIT")
            except BaseException as exc:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if isinstance(exc, sqlite3.Error):
                    translated = _translate(exc, self.directory)
                    if translated is not None:
                        raise translated from None
                raise
            else:
                if conn.in_transaction:  # a read transaction ends without writing anything
                    conn.execute("ROLLBACK")
        finally:
            self._active = False

    def set_busy_timeout(self, ms: int) -> None:
        """How long the next transactions wait for a lock another connection holds."""
        if self._conn is None:
            raise RuntimeError("the store is closed")
        self._conn.execute(f"PRAGMA busy_timeout = {int(ms)}")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """One read transaction: every query inside sees one snapshot."""
        with self._transaction("BEGIN", write=False) as conn:
            yield conn

    @contextmanager
    def write(self) -> Iterator[Tx]:
        """One ``BEGIN IMMEDIATE`` transaction, committed on success, rolled back on any error."""
        with self._transaction("BEGIN IMMEDIATE", write=True) as conn:
            yield Tx(self, conn)


def _version(conn: sqlite3.Connection) -> tuple[int, int]:
    app = int(conn.execute("PRAGMA application_id").fetchone()[0])
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return app, version


def _newer(version: int) -> TqError:
    return TqError(
        "schema_newer",
        f"the store has schema version {version} but this ticket-queue knows up to "
        f"{SCHEMA_VERSION}; upgrade ticket-queue (the store is left untouched)",
    )


def _probe_failure(exc: sqlite3.Error, directory: Path) -> TqError:
    """A failed header or table probe: busy stays busy, a non-database error is a bug (re-raised),
    anything else is an unreadable store (the message never carries file text)."""
    if not isinstance(exc, sqlite3.DatabaseError) or isinstance(
        exc, (sqlite3.ProgrammingError, sqlite3.NotSupportedError)
    ):
        raise exc  # API misuse is a bug, not a damaged store
    if (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF in _BUSY:
        raise exc
    return _unreadable(directory)


def _expected_tables(version: int) -> list[str]:
    names: list[str] = []
    for number, steps in MIGRATIONS:
        if number <= version:
            for step in steps:
                if isinstance(step, str):
                    names += re.findall(r"CREATE TABLE (\w+)", step)
    return names


def _check_ours(conn: sqlite3.Connection, version: int, directory: Path) -> None:
    """A store at ``version >= 1`` has its tables and the seq row."""
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not set(_expected_tables(min(version, SCHEMA_VERSION))) <= have:
        raise _unreadable(directory)
    if get_meta(conn, META_SEQ) is None:
        raise _unreadable(directory)


def _classify(conn: sqlite3.Connection, directory: Path) -> int:
    """Check the file is ours or fresh; return its version (0 for a fresh file).

    Every probe reads one snapshot: another process may migrate a fresh file between two
    autocommit statements, and mixed before/after reads look like a file that is not ours. The
    read transaction ends here, before the WAL switch and the migration (neither can run in one)."""
    try:
        conn.execute("BEGIN")  # deferred: the first read fixes the snapshot for all the probes
        try:
            return _classify_snapshot(conn, directory)
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        raise _probe_failure(exc, directory) from None


def _classify_snapshot(conn: sqlite3.Connection, directory: Path) -> int:
    app, version = _version(conn)  # raises for a file that is not a database
    if app != APPLICATION_ID:
        # not ours, whatever its user_version: never migrated, never called "newer"
        if app != 0 or version != 0:
            raise _unreadable(directory)
        if conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
            raise _unreadable(directory)
        return 0
    if version > SCHEMA_VERSION:
        raise _newer(version)
    if version == 0:
        if conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
            raise _unreadable(directory)
        return 0
    _check_ours(conn, version, directory)
    return version


def _set_wait(conn: sqlite3.Connection, deadline: float) -> None:
    """The busy handler waits at most the time that is left of the one budget."""
    left_ms = max(5, int((deadline - _monotonic()) * 1000))
    conn.execute(f"PRAGMA busy_timeout = {left_ms}")


def _prepare(conn: sqlite3.Connection, directory: Path, deadline: float) -> None:
    """Check the file is ours, set the connection up, migrate."""
    version = _classify(conn, directory)
    conn.execute("PRAGMA secure_delete = ON")  # deleted ticket text is overwritten
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute("PRAGMA synchronous = FULL")
    _enable_wal(conn, deadline)
    if version < SCHEMA_VERSION:
        _migrate(conn)


def _prepare_retrying(conn: sqlite3.Connection, directory: Path, budget_ms: int) -> None:
    """``_prepare`` again while another process holds a lock SQLite's busy handler skips (WAL
    recovery, the first journal-mode switch); it is idempotent and a failed attempt rolled back.
    The whole wait, busy handler included, stays inside ``budget_ms``."""
    deadline = _monotonic() + budget_ms / 1000
    while True:
        _set_wait(conn, deadline)
        try:
            _prepare(conn, directory, deadline)
            break
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in _BUSY:
                raise
            if _monotonic() >= deadline:
                raise
        _sleep(0.01)
    conn.execute(f"PRAGMA busy_timeout = {budget_ms}")  # the transactions' own wait


def _enable_wal(conn: sqlite3.Connection, deadline: float) -> None:
    """Switch to WAL (persistent). SQLite does not always run the busy handler for this switch
    when another process is opening the same new file, and may answer with the old mode instead
    of an error, so retry until the deadline; then say what was seen."""
    busy = False
    while True:
        _set_wait(conn, deadline)
        try:
            if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                return
            if str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower() == "wal":
                return
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in _BUSY:
                raise
            busy = True
        if _monotonic() >= deadline:
            if busy:
                raise TqError(
                    "unavailable",
                    "the store is busy: another ticket-queue process is opening it; retry",
                    reason="contended",
                )
            raise TqError(
                "unavailable",
                "the store cannot use write-ahead logging here (the journal mode stays as it is); "
                "the state directory may be on a file system that does not support it",
            )
        _sleep(0.01)


def _migrate(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        _, current = _version(conn)  # another process may have migrated while we waited
        if current > SCHEMA_VERSION:
            raise _newer(current)
        for number, steps in MIGRATIONS:
            if number <= current:
                continue
            for step in steps:
                if isinstance(step, str):
                    conn.execute(step)
                else:
                    step(conn)
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
