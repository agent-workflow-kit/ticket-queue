"""Per-object leases with a heartbeat and a takeover (docs/interface.md: Concurrency).

``refresh`` and ``rerank`` hold one lease per board (object ``refresh:<board>`` or
``rerank:<board>``) for their whole run. A second caller gets ``None`` ("already running").

Identity. A holder is ``(pid, start, token)``. ``pid`` and ``start`` come from the operating system
(``/proc/<pid>/stat`` start time plus the boot id, so a reused pid differs), ``token`` is 128
random bits kept only in memory and in the row. No argument, environment variable or config value
ever reaches a lease row; the object name is checked against a closed grammar.

Takeover. Only inside one ``BEGIN IMMEDIATE`` transaction, as a compare-and-swap on the token, and
only when all hold: the lease expired more than ``TAKEOVER_GRACE_S`` ago by the wall clock and the
recorded holder is not verifiably alive (its pid is gone, it is a zombie, or its start time
differs; when identity cannot be verified, as without ``/proc``, the expiry and the grace alone
decide; a holder recorded with start ``unknown`` on a ``/proc`` system is likewise judged by the
expiry and the grace alone, and so is one whose ``/proc`` entry exists but cannot be read, such as
with ``EMFILE``; only a pid that is gone counts as dead). A lease whose expiry cannot
be parsed is taken over only from a holder that is verifiably dead. A holder that is alive with the
recorded start time is never taken over, whatever the clocks say, so a wall-clock step or a long
fetch cannot hand a live run's board to a second one. A verifiably dead holder whose expiry is more
than two TTLs ahead of the acquirer's clock (a forward clock step before it died) counts as expired
at once; the compare-and-swap still applies.

Clocks. Expiry is wall-clock text (it must be comparable between processes); a renewal never
shortens a sane one (a backwards step of up to two TTLs cannot make a lease look younger than it
was), but an expiry more than two TTLs ahead of the renewing clock is reset to now plus the TTL, so
one forward clock step cannot pin a dead holder's lease far in the future. The heartbeat's pacing
is ``threading.Event.wait`` (monotonic). Time is injectable: ``Store.now`` for acquire, ``clock``
for beats.

Heartbeat. A daemon thread opens its own short-lived ``Store`` for each beat, so no connection or
lock is held between beats. It stops on release, on loss and at interpreter exit, and never runs in
a forked child (every method checks the owning pid; a child's ``release``/``renew`` do nothing).

Signals. This module installs no handler: ``cli._signal_exits`` turns SIGINT, SIGTERM and SIGHUP
into an exception raised in the main thread (no database work in the handler), ``held()`` releases
in its ``__exit__``. A hard kill leaves the row for takeover.
"""

from __future__ import annotations

import atexit
import os
import re
import secrets
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from . import grammars
from .exitcodes import TqError
from .store import Store, Tx, format_ts

LEASE_TTL_S = 120
HEARTBEAT_S = 30
TAKEOVER_GRACE_S = 30
KINDS = ("refresh", "rerank")
UNKNOWN_START = "unknown"
_JOIN_S = 15.0
_BEAT_BUSY_MS = 5000
_TS = "%Y-%m-%dT%H:%M:%SZ"

HolderState = Literal["alive", "dead", "unknown"]


def lease_object(kind: str, board: str) -> str:
    """``<kind>:<board>``; anything outside the closed grammar is exit 2."""
    if kind not in KINDS:
        raise TqError("invalid_argument", f"a lease kind is one of {', '.join(KINDS)}")
    return f"{kind}:{grammars.board_name(board)}"


# -- process identity ------------------------------------------------------------------------------


def proc_available() -> bool:
    return os.path.exists("/proc/self/stat")


_boot: str | None = None  # only a successful read is cached


def _boot_id() -> str:
    global _boot
    if _boot is not None:
        return _boot
    try:
        raw = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "noboot"
    if not re.fullmatch(r"[0-9a-f-]{1,64}", raw):
        return "noboot"
    _boot = raw
    return raw


def process_start(pid: int) -> str | None:
    """``<boot id>:<start ticks>`` of a live process; ``None`` when it is gone (no such process or a
    zombie); ``"unknown"`` when it cannot be told (no ``/proc``, or an entry that cannot be read,
    such as ``EMFILE``). The start time never changes for one process and differs
    for a reused pid."""
    if not isinstance(pid, int) or pid <= 0 or pid > 2**31:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return UNKNOWN_START
    try:
        rest = raw[raw.rindex(b")") + 2 :].split()  # comm may hold spaces and parentheses
        if rest[0] in (b"Z", b"X"):
            return None
        return f"{_boot_id()}:{int(rest[19])}"
    except (ValueError, IndexError):
        return None


def holder_state(pid: int, start: str) -> HolderState:
    """Is the recorded holder alive, dead, or impossible to verify?"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return "dead"
    if pid <= 0 or pid > 2**31:
        return "dead"
    if proc_available():
        now = process_start(pid)
        if now is None:
            return "dead"
        if now == UNKNOWN_START or start == UNKNOWN_START:
            return "unknown"
        return "alive" if now == start else "dead"
    try:
        os.kill(pid, 0)  # signal 0 only probes
    except ProcessLookupError:
        return "dead"
    except OSError:
        return "unknown"
    return "unknown"


def _parse(text: object) -> datetime | None:
    try:
        return datetime.strptime(str(text), _TS).replace(tzinfo=UTC)
    except ValueError:
        return None


# -- the lease ---------------------------------------------------------------------------------

_LIVE: weakref.WeakSet[Lease] = weakref.WeakSet()


@atexit.register
def _stop_all() -> None:
    for lease in list(_LIVE):
        lease.stop_heartbeat()


def _real_now() -> datetime:
    return datetime.now(UTC)


class Lease:
    """A held lease. Create one with ``try_acquire`` or ``held``."""

    def __init__(
        self,
        *,
        directory: Path,
        obj: str,
        token: str,
        start: str,
        ttl_s: int,
        heartbeat_s: float,
        clock: Callable[[], datetime],
        took_over: bool,
    ) -> None:
        self.directory = directory
        self.object = obj
        self.pid = os.getpid()
        self.start = start
        self.ttl_s = ttl_s
        self.heartbeat_s = heartbeat_s
        self.took_over = took_over
        self.last_beat_error: str | None = None  # the class name of the last failed beat
        self._token = token
        self._clock = clock
        self._state = threading.Lock()
        self._lost = False
        self._released = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        _LIVE.add(self)

    def __repr__(self) -> str:  # never the token
        return f"Lease({self.object!r}, pid={self.pid}, lost={self._lost})"

    @property
    def lost(self) -> bool:
        return self._lost

    @property
    def heartbeat_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive() and os.getpid() == self.pid

    def _ours(self) -> bool:
        """False in a forked child, after release and after loss."""
        return os.getpid() == self.pid and not self._released and not self._lost

    def _mark_lost(self) -> None:
        self._lost = True
        self._stop.set()

    # renew / verify / release

    def renew(self, now: datetime | None = None) -> bool:
        """One heartbeat (its own connection and transaction). ``False`` when the lease is no
        longer ours (taken over, released or in a forked child); a busy store raises."""
        if not self._ours():
            return False
        when = now if now is not None else self._clock()
        with Store.open(self.directory, now=when, busy_timeout_ms=_BEAT_BUSY_MS) as s:
            with s.write() as tx:
                # Timestamps are fixed-width text, so text order is time order. A sane expiry (at
                # most two TTLs ahead of this clock) is never shortened; a farther one is the mark
                # of a clock step and is reset.
                changed = tx.conn.execute(
                    "UPDATE leases SET expires_at = CASE WHEN expires_at > ? THEN ? "
                    "ELSE MAX(expires_at, ?) END, heartbeat_at = ? "
                    "WHERE object = ? AND token = ? AND holder_pid = ?",
                    (
                        format_ts(when + timedelta(seconds=2 * self.ttl_s)),
                        format_ts(when + timedelta(seconds=self.ttl_s)),
                        format_ts(when + timedelta(seconds=self.ttl_s)),
                        format_ts(when),
                        self.object,
                        self._token,
                        self.pid,
                    ),
                ).rowcount
        if changed != 1:
            self._mark_lost()
            return False
        return True

    def beat(self) -> bool:
        """``renew`` for the thread: a failure is recorded and retried at the next beat. ``False``
        means stop (lost, released or not the owner)."""
        try:
            ok = self.renew()
        except Exception as exc:  # a busy or unreadable store must not kill the heartbeat
            self.last_beat_error = type(exc).__name__
            return self._ours()
        self.last_beat_error = None
        return ok

    def assert_held(self, tx: Tx) -> None:
        """Inside a write transaction (the commit phase): the row is still ours, else exit 12."""
        found = None
        if os.getpid() == self.pid and not self._released:
            found = tx.conn.execute(
                "SELECT holder_pid, token FROM leases WHERE object = ?", (self.object,)
            ).fetchone()
        if found is None or found[1] != self._token or found[0] != self.pid:
            self._mark_lost()
            raise TqError(
                "unavailable",
                f"the lease {self.object} was lost (another process took it over); "
                "nothing was written",
            )

    def release(self) -> bool:
        """Stop the heartbeat, delete our row. Idempotent; ``True`` when a row was deleted. The
        lease counts as released only after the delete succeeded: a failure to reach the store
        propagates and a later ``release`` retries (the heartbeat stays stopped)."""
        if os.getpid() != self.pid or self._released:
            return False
        self.stop_heartbeat()
        with self._state:
            if self._released:
                return False
            with Store.open(self.directory, now=self._clock(), busy_timeout_ms=_BEAT_BUSY_MS) as s:
                with s.write() as tx:
                    deleted = tx.conn.execute(
                        "DELETE FROM leases WHERE object = ? AND token = ? AND holder_pid = ?",
                        (self.object, self._token, self.pid),
                    ).rowcount
            self._released = True
        return deleted == 1

    # heartbeat thread

    def start_heartbeat(self) -> None:
        if self._thread is not None or not self._ours():
            return
        self._thread = threading.Thread(
            target=self._run, name=f"ticket-queue-lease-{self.object}", daemon=True
        )
        self._thread.start()

    def stop_heartbeat(self) -> None:
        thread = self._thread
        if thread is None or os.getpid() != self.pid:
            return
        self._stop.set()
        if thread is not threading.current_thread():
            thread.join(_JOIN_S)

    def _run(self) -> None:
        while not self._stop.wait(self.heartbeat_s):
            if not self._ours() or not self.beat():
                return


def try_acquire(
    store: Store,
    kind: str,
    board: str,
    *,
    ttl_s: int = LEASE_TTL_S,
    heartbeat_s: float = HEARTBEAT_S,
    grace_s: int = TAKEOVER_GRACE_S,
    heartbeat: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> Lease | None:
    """Take the lease of ``<kind>:<board>`` or return ``None`` (held by a live or not yet expired
    holder). One write transaction; it never waits for a holder. ``store.now`` is the time."""
    if ttl_s < 1 or heartbeat_s <= 0 or heartbeat_s >= ttl_s or grace_s < 0:
        raise ValueError("need ttl_s >= 1, 0 < heartbeat_s < ttl_s and grace_s >= 0")
    obj = lease_object(kind, board)
    now = store.now
    start = process_start(os.getpid()) or UNKNOWN_START
    token = secrets.token_hex(16)
    expires = format_ts(now + timedelta(seconds=ttl_s))
    took_over = False
    lease: Lease | None = None
    try:
        with store.write() as tx:
            found = tx.conn.execute(
                "SELECT holder_pid, holder_start, token, expires_at, rowid FROM leases "
                "WHERE object = ?",
                (obj,),
            ).fetchone()
            if found is None:
                tx.conn.execute(
                    "INSERT INTO leases(object, holder_pid, holder_start, expires_at, token, "
                    "heartbeat_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (obj, os.getpid(), start, expires, token, format_ts(now)),
                )
            else:
                pid, held_start, _held_token, held_expiry, rowid = found
                expiry = _parse(held_expiry)
                state = holder_state(pid, str(held_start))
                if expiry is None:
                    if state != "dead":  # no usable expiry: only a verifiably dead holder loses it
                        return None
                elif not (state == "dead" and expiry > now + timedelta(seconds=2 * ttl_s)) and (
                    now <= expiry + timedelta(seconds=grace_s) or state == "alive"
                ):
                    return None  # a dead holder's expiry far ahead (a clock step) counts as expired
                # by rowid: a damaged token or expiry has no name to compare (D-35); the write
                # transaction already holds the lock, so the row cannot change under the swap
                swapped = tx.conn.execute(
                    "UPDATE leases SET holder_pid = ?, holder_start = ?, expires_at = ?, "
                    "token = ?, heartbeat_at = ? WHERE rowid = ? AND holder_pid = ?",
                    (
                        os.getpid(),
                        start,
                        expires,
                        token,
                        format_ts(now),
                        rowid,
                        pid,
                    ),
                ).rowcount
                if swapped != 1:
                    return None
                took_over = True
        lease = Lease(
            directory=store.directory,
            obj=obj,
            token=token,
            start=start,
            ttl_s=ttl_s,
            heartbeat_s=heartbeat_s,
            clock=clock or _real_now,
            took_over=took_over,
        )
        if heartbeat:
            lease.start_heartbeat()
    except BaseException:  # an interrupt must not leave a row and a beating thread behind
        if lease is not None:
            lease.stop_heartbeat()
            lease._released = True
        with suppress(Exception), store.write() as tx:
            tx.conn.execute(
                "DELETE FROM leases WHERE object = ? AND token = ? AND holder_pid = ?",
                (obj, token, os.getpid()),
            )
        raise
    return lease


@contextmanager
def held(
    store: Store,
    kind: str,
    board: str,
    *,
    ttl_s: int = LEASE_TTL_S,
    heartbeat_s: float = HEARTBEAT_S,
    grace_s: int = TAKEOVER_GRACE_S,
    heartbeat: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> Iterator[Lease | None]:
    """``try_acquire``, released on exit however the block ends (an error, ``KeyboardInterrupt`` or
    the CLI's signal exception); a failed release is retried once. Yields ``None`` when the lease
    is held elsewhere."""
    lease: Lease | None = None
    try:
        lease = try_acquire(
            store,
            kind,
            board,
            ttl_s=ttl_s,
            heartbeat_s=heartbeat_s,
            grace_s=grace_s,
            heartbeat=heartbeat,
            clock=clock,
        )
        yield lease
    finally:
        if lease is not None:
            for attempt in (1, 2):
                try:
                    lease.release()
                    break
                except (TqError, sqlite3.Error):
                    if attempt == 2:  # the row is left to expire and be taken over
                        lease.last_beat_error = "release"
