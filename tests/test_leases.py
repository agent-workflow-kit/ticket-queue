"""Leases: acquire, heartbeat, takeover, release, crash recovery (issue #13)."""

from __future__ import annotations

import errno
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ticket_queue import leases, store
from ticket_queue.exitcodes import TqError
from ticket_queue.store import Store, format_ts

from .helpers import clean_env, wait_until

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
OBJ = "refresh:main"


def state(tmp_path: Path) -> Path:
    return tmp_path / "state" / "ticket-queue"


def at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def row(d: Path, obj: str = OBJ) -> tuple[object, ...] | None:
    with sqlite3.connect(d / "state.db") as db:
        found = db.execute(
            "SELECT holder_pid, holder_start, token, expires_at, heartbeat_at FROM leases "
            "WHERE object = ?",
            (obj,),
        ).fetchone()
    return None if found is None else tuple(found)


def recorded_expiry(d: Path) -> datetime:
    """The ``expires_at`` of the refresh lease row, as an aware datetime."""
    found = row(d)
    assert found is not None
    return datetime.strptime(str(found[3]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def acquire(d: Path, when: datetime, **kw: object) -> leases.Lease | None:
    kw.setdefault("heartbeat", False)
    with Store.open(d, now=when) as s:
        return leases.try_acquire(s, "refresh", "main", **kw)  # type: ignore[arg-type]


def simulate_takeover(d: Path, first: str = "x") -> None:
    """Another holder takes the row by force: overwrite the token's first character with one
    ``token_hex`` can never produce, so the token always changes."""
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET token = ? || substr(token, 2)", (first,))


def _lease_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("ticket-queue-lease")]


@pytest.fixture(autouse=True)
def _no_leaked_heartbeats() -> Iterator[None]:
    """A failing test must not leave a heartbeat thread running into the next test."""
    yield
    leases._stop_all()
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and _lease_threads():
        time.sleep(0.01)
    leftovers = _lease_threads()
    assert not leftovers, f"heartbeat threads still alive after _stop_all(): {leftovers}"


# --- the schema ---------------------------------------------------------------------------------


def test_migration_2_adds_the_lease_columns_without_touching_v1() -> None:
    assert [v for v, _ in store.MIGRATIONS][:2] == [1, 2]
    steps = store.MIGRATIONS[1][1]
    assert all(isinstance(s, str) and s.startswith("ALTER TABLE leases ADD COLUMN") for s in steps)


def test_a_v1_store_with_a_lease_row_migrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    monkeypatch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:1])
    monkeypatch.setattr(store, "SCHEMA_VERSION", 1)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("INSERT INTO leases VALUES ('refresh:old', 1, 'x', '2020-01-01T00:00:00Z')")
    monkeypatch.undo()
    with Store.open(d, now=NOW) as s, s.read() as conn:
        found = conn.execute("SELECT object, token, heartbeat_at FROM leases").fetchall()
    assert [tuple(r) for r in found] == [("refresh:old", "", None)]


# --- names and identity -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["refresh", "rerank"])
def test_lease_object_names(kind: str) -> None:
    assert leases.lease_object(kind, "main") == f"{kind}:main"


@pytest.mark.parametrize(
    ("kind", "board"),
    [
        ("claim", "main"),
        ("refresh", ""),
        ("refresh", "Main"),
        ("refresh", "a" * 65),
        ("refresh", "x'; DROP TABLE leases;--"),
        ("refresh", "a\nb"),
        ("refresh", "bö"),
        ("refresh:x", "main"),
    ],
)
def test_hostile_lease_names_are_refused(kind: str, board: str) -> None:
    with pytest.raises(TqError) as e:
        leases.lease_object(kind, board)
    assert e.value.code == "invalid_argument"


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_process_start_is_stable_and_differs_per_process() -> None:
    mine = leases.process_start(os.getpid())
    assert mine is not None and mine == leases.process_start(os.getpid())
    assert leases.process_start(0) is None
    assert leases.process_start(2**31 - 1) is None


def test_holder_state_of_this_process_and_garbage() -> None:
    start = leases.process_start(os.getpid()) or "unknown"
    assert leases.holder_state(os.getpid(), start) in {"alive", "unknown"}
    assert leases.holder_state(0, start) == "dead"
    assert leases.holder_state(-5, start) == "dead"
    assert leases.holder_state(2**70, start) == "dead"
    assert leases.holder_state(2**31 - 1, start) == "dead"


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_a_reused_pid_with_another_start_time_is_dead() -> None:
    assert leases.holder_state(os.getpid(), "someboot:1") == "dead"


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_a_zombie_is_dead(tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"], env=clean_env(tmp_path))
    try:

        def zombie() -> bool:  # exited, not yet reaped
            stat = Path(f"/proc/{child.pid}/stat").read_bytes()
            return stat.rsplit(b")", 1)[1].split()[0] == b"Z"

        wait_until("the child to exit", zombie)
        assert leases.process_start(child.pid) is None
    finally:
        child.wait(timeout=30)


def test_without_proc_a_live_pid_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leases, "proc_available", lambda: False)
    assert leases.holder_state(os.getpid(), "unknown") == "unknown"
    assert leases.holder_state(2**31 - 1, "unknown") == "dead"


# --- acquire, renew, release --------------------------------------------------------------------


def test_acquire_records_identity_and_times(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    pid, start, token, expires, beat = row(d)  # type: ignore[misc]
    assert pid == os.getpid()
    assert start == (leases.process_start(os.getpid()) or "unknown")
    assert isinstance(token, str) and len(token) == 32 and int(token, 16) >= 0
    assert expires == format_ts(at(120))
    assert beat == format_ts(NOW)
    assert lease.object == OBJ and not lease.lost and not lease.took_over
    assert token not in repr(lease)


def test_tokens_are_random(tmp_path: Path) -> None:
    a = acquire(state(tmp_path / "a"), NOW)
    b = acquire(state(tmp_path / "b"), NOW)
    assert a is not None and b is not None
    assert a._token != b._token


def test_a_second_acquirer_is_refused_while_the_lease_is_live(tmp_path: Path) -> None:
    d = state(tmp_path)
    assert acquire(d, NOW) is not None
    assert acquire(d, at(1)) is None
    assert acquire(d, at(119)) is None


def test_the_same_process_cannot_hold_a_lease_twice(tmp_path: Path) -> None:
    d = state(tmp_path)
    assert acquire(d, NOW) is not None
    assert acquire(d, at(10_000)) is None  # alive holder: even an expired lease is not taken


def test_leases_of_other_objects_are_independent(tmp_path: Path) -> None:
    d = state(tmp_path)
    assert acquire(d, NOW) is not None
    with Store.open(d, now=NOW) as s:
        other = leases.try_acquire(s, "rerank", "main", heartbeat=False)
        third = leases.try_acquire(s, "refresh", "other", heartbeat=False)
    assert other is not None and third is not None


def test_renew_extends_expiry_and_records_the_beat(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    assert lease.renew(at(30)) is True
    _, _, _, expires, beat = row(d)  # type: ignore[misc]
    assert expires == format_ts(at(150)) and beat == format_ts(at(30))


def test_renew_never_shortens_the_expiry_on_a_backwards_clock_jump(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    assert lease.renew(at(-60)) is True  # a small step back: the sane expiry stays
    assert row(d)[3] == format_ts(at(120))  # type: ignore[index]


def test_a_forward_clock_step_does_not_pin_the_expiry_far_in_the_future(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    assert lease.renew(at(86_400)) is True  # the wall clock stepped a day forward ...
    assert lease.renew(at(30)) is True  # ... and back: the expiry follows the clock again
    assert row(d)[3] == format_ts(at(150))  # type: ignore[index]


def test_release_deletes_only_our_row_and_is_idempotent(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    assert lease.release() is True
    assert row(d) is None
    assert lease.release() is False
    assert lease.renew(at(1)) is False  # a released lease is gone
    assert acquire(d, at(1)) is not None  # free again at once


def test_release_after_takeover_leaves_the_new_holders_row(tmp_path: Path) -> None:
    d = state(tmp_path)
    old = acquire(d, NOW)
    assert old is not None
    simulate_takeover(d)  # another holder takes the row by force
    before = row(d)
    assert old.release() is False
    assert row(d) == before


@pytest.mark.parametrize("digit", "0123456789abcdef")
def test_a_takeover_changes_the_token_whatever_its_first_character(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, digit: str
) -> None:
    d = state(tmp_path)
    monkeypatch.setattr(leases.secrets, "token_hex", lambda n: digit * (2 * n))
    old = acquire(d, NOW)
    assert old is not None
    before = row(d)
    assert before is not None and str(before[2])[0] == digit
    simulate_takeover(d)
    after = row(d)
    assert after is not None and after[2] != before[2]
    assert old.release() is False  # the lease learns the row is no longer its own
    assert row(d) == after


def test_the_fixture_stops_a_heartbeat_a_test_left_running(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW, heartbeat=True, heartbeat_s=0.02, clock=Ticker())
    assert lease is not None and lease.heartbeat_running
    leases._stop_all()  # what the autouse fixture does after every test
    assert not lease.heartbeat_running
    assert not [t for t in threading.enumerate() if t.name.startswith("ticket-queue-lease")]


# --- takeover -----------------------------------------------------------------------------------


def seed(d: Path, *, pid: int, start: str, expires: datetime, obj: str = OBJ) -> None:
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute(
            "INSERT INTO leases(object, holder_pid, holder_start, expires_at, token, heartbeat_at) "
            "VALUES (?, ?, ?, ?, 'a' || hex(randomblob(15)), NULL)",
            (obj, pid, start, format_ts(expires)),
        )


def dead_pid(tmp_path: Path) -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"], env=clean_env(tmp_path))
    child.wait(timeout=30)
    return child.pid


def test_a_dead_holder_is_not_taken_over_before_expiry_plus_grace(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=at(100))
    assert acquire(d, at(100)) is None  # not yet expired
    assert acquire(d, at(101)) is None  # expired, inside the grace
    assert acquire(d, at(100 + leases.TAKEOVER_GRACE_S)) is None  # the grace is exclusive
    taken = acquire(d, at(101 + leases.TAKEOVER_GRACE_S))
    assert taken is not None and taken.took_over


def test_takeover_replaces_identity_and_expiry(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=at(0))
    when = at(1000)
    lease = acquire(d, when)
    assert lease is not None
    pid, _, token, expires, beat = row(d)  # type: ignore[misc]
    assert pid == os.getpid() and token == lease._token
    assert expires == format_ts(when + timedelta(seconds=120)) and beat == format_ts(when)


def test_a_live_holder_with_an_expired_lease_is_not_taken_over(tmp_path: Path) -> None:
    d = state(tmp_path)
    start = leases.process_start(os.getpid())
    if start is None:
        pytest.skip("needs /proc")
    seed(d, pid=os.getpid(), start=start, expires=at(0))
    assert acquire(d, at(100_000)) is None


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_a_reused_pid_is_taken_over_by_start_time(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=os.getpid(), start="otherboot:12345", expires=at(0))
    assert acquire(d, at(1000)) is not None


def test_a_holder_that_cannot_be_verified_is_taken_over_only_after_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    monkeypatch.setattr(leases, "proc_available", lambda: False)
    seed(d, pid=os.getpid(), start="unknown", expires=at(0))
    assert acquire(d, at(leases.TAKEOVER_GRACE_S)) is None
    assert acquire(d, at(leases.TAKEOVER_GRACE_S + 1)) is not None


def test_a_forward_clock_jump_does_not_steal_from_a_live_holder(tmp_path: Path) -> None:
    d = state(tmp_path)
    holder = acquire(d, NOW)
    assert holder is not None
    assert acquire(d, at(86_400)) is None  # the wall clock stepped a day: the holder is alive


def test_a_backwards_clock_keeps_the_lease_held(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=at(100))
    assert acquire(d, at(-100)) is None  # a bigger step is the far-ahead rule


@pytest.mark.parametrize("bad", ["", "garbage", "2026-13-45T99:00:00Z", "0"])
def test_a_corrupt_expiry_counts_as_expired_for_a_dead_holder(tmp_path: Path, bad: str) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=NOW)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET expires_at = ?", (bad,))
    assert acquire(d, NOW) is not None


def test_a_corrupt_pid_counts_as_a_dead_holder(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=0, start="x", expires=at(0))
    assert acquire(d, at(1000)) is not None


def test_the_old_holder_learns_it_lost_the_lease(tmp_path: Path) -> None:
    d = state(tmp_path)
    old = acquire(d, NOW)
    assert old is not None
    simulate_takeover(d)  # a takeover (the holder looked dead)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET holder_pid = holder_pid + 1")
    assert old.renew(at(10)) is False
    assert old.lost
    with Store.open(d, now=NOW) as s, s.write() as tx, pytest.raises(TqError) as e:
        old.assert_held(tx)
    assert e.value.code == "unavailable"


def test_assert_held_passes_for_the_holder(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    with Store.open(d, now=NOW) as s, s.write() as tx:
        lease.assert_held(tx)


def test_assert_held_fails_once_the_row_is_gone(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("DELETE FROM leases")
        with pytest.raises(TqError):
            lease.assert_held(tx)
    assert lease.lost


def test_the_takeover_is_one_compare_and_swap(tmp_path: Path) -> None:
    # two acquirers that both saw the same dead holder: the second one's swap finds a new token
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=at(0))
    first = acquire(d, at(1000))
    assert first is not None
    second = acquire(d, at(1000))
    assert second is None
    assert row(d)[2] == first._token  # type: ignore[index]


# --- the heartbeat ------------------------------------------------------------------------------


class Ticker:
    """A clock that moves ten seconds on every reading (any thread)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = NOW

    def __call__(self) -> datetime:
        with self._lock:
            self._now += timedelta(seconds=10)
            return self._now


def test_the_heartbeat_thread_renews_and_stops_cleanly(tmp_path: Path) -> None:
    d = state(tmp_path)
    clock = Ticker()
    lease = acquire(d, NOW, heartbeat=True, heartbeat_s=0.02, clock=clock)
    assert lease is not None
    assert lease.heartbeat_running
    first = row(d)[4]  # type: ignore[index]
    wait_until("the heartbeat to renew", lambda: row(d)[4] != first)  # type: ignore[index]
    # no write lock is held between beats: a second writer is never refused
    with Store.open(d, now=NOW, busy_timeout_ms=5000) as s:
        for _ in range(10):
            with s.write() as tx:
                tx.set_meta("probe", "1")
    assert lease.release() is True
    assert not lease.heartbeat_running
    assert not [t for t in threading.enumerate() if t.name.startswith("ticket-queue-lease")]
    assert row(d) is None


def test_the_heartbeat_stops_when_the_lease_is_lost(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW, heartbeat=True, heartbeat_s=0.02, clock=Ticker())
    assert lease is not None
    simulate_takeover(d)
    wait_until("the lease to be marked lost", lambda: lease.lost)
    wait_until("the heartbeat to stop", lambda: not lease.heartbeat_running)
    lease.release()


def test_a_failing_beat_keeps_the_lease_and_the_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW, heartbeat=False, clock=Ticker())
    assert lease is not None
    real = Store.open
    calls = {"n": 0}

    def flaky(*a: object, **kw: object) -> Store:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TqError("unavailable", "busy", reason="contended")
        return real(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(Store, "open", staticmethod(flaky))
    assert lease.beat() is True  # a busy store: try again at the next beat
    assert lease.last_beat_error == "TqError"
    assert lease.beat() is True
    assert lease.last_beat_error is None and not lease.lost


def test_release_stops_a_heartbeat_that_is_mid_wait(tmp_path: Path) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW, heartbeat=True, heartbeat_s=100)
    assert lease is not None
    assert lease.release() is True  # not after the 100 s beat: the wait is interrupted
    assert not lease.heartbeat_running
    assert _lease_threads() == []


def test_invalid_timings_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        acquire(state(tmp_path), NOW, heartbeat_s=200)
    with pytest.raises(ValueError):
        acquire(state(tmp_path), NOW, ttl_s=0)


def test_held_context_releases_on_error_and_on_base_exceptions(tmp_path: Path) -> None:
    d = state(tmp_path)
    for exc in (RuntimeError("boom"), KeyboardInterrupt()):
        with Store.open(d, now=NOW) as s:
            with pytest.raises(type(exc)), leases.held(s, "refresh", "main", heartbeat=False) as l1:
                assert l1 is not None and row(d) is not None
                raise exc
        assert row(d) is None


def test_held_context_yields_none_when_busy(tmp_path: Path) -> None:
    d = state(tmp_path)
    assert acquire(d, NOW) is not None
    with Store.open(d, now=at(5)) as s, leases.held(s, "refresh", "main", heartbeat=False) as got:
        assert got is None
    assert row(d) is not None  # the other holder's row is untouched


def test_a_lease_row_never_holds_untrusted_text(tmp_path: Path) -> None:
    d = state(tmp_path)
    assert acquire(d, NOW) is not None
    cells = row(d)
    assert cells is not None
    assert isinstance(cells[0], int)
    for text in cells[1:]:
        assert isinstance(text, str) and text.isascii() and "\n" not in text


# --- processes ----------------------------------------------------------------------------------

HOLDER = """
import sys, time
from datetime import UTC, datetime
from pathlib import Path
from ticket_queue import leases
from ticket_queue.store import Store
d, marker = Path(sys.argv[1]), Path(sys.argv[2])
s = Store.open(d)
lease = leases.try_acquire(s, "refresh", "main")
assert lease is not None
tmp = marker.with_suffix(".tmp")
tmp.write_text(str(lease.pid))
tmp.rename(marker)
time.sleep(120)
"""

CONTENDER = """
import sys, time
from pathlib import Path
from datetime import UTC, datetime
from ticket_queue import leases
from ticket_queue.store import Store
d, go, out, stop = (Path(a) for a in sys.argv[1:5])
deadline = time.monotonic() + 60
while not go.exists():
    assert time.monotonic() < deadline
    time.sleep(0.005)
s = Store.open(d)
lease = leases.try_acquire(s, "refresh", "main", ttl_s=3600, heartbeat=False)
tmp = out.with_suffix(".tmp")
tmp.write_text("won" if lease is not None else "lost")
tmp.rename(out)
while lease is not None and not stop.exists():
    assert time.monotonic() < deadline
    time.sleep(0.005)
if lease is not None:
    lease.release()
"""

SIGNALLED = """
import sys, time
from pathlib import Path
from ticket_queue import leases
from ticket_queue.cli import _signal_exits, _Signalled
from ticket_queue.store import Store
d, marker = Path(sys.argv[1]), Path(sys.argv[2])
try:
    with _signal_exits():
        with Store.open(d) as s, leases.held(s, "refresh", "main") as lease:
            assert lease is not None
            marker.write_text("held")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                time.sleep(0.01)
except _Signalled as sig:
    sys.exit(sig.exit_code)
"""

FORKER = """
import os, sys, threading, time
from pathlib import Path
from ticket_queue import leases
from ticket_queue.store import Store
d, marker = Path(sys.argv[1]), Path(sys.argv[2])
s = Store.open(d)
lease = leases.try_acquire(s, "refresh", "main", heartbeat_s=0.02)
assert lease is not None and lease.heartbeat_running
pid = os.fork()
if pid == 0:
    ok = (
        threading.active_count() == 1
        and not lease.heartbeat_running
        and lease.release() is False
        and lease.renew() is False
        and lease.beat() is False
    )
    time.sleep(0.3)
    os._exit(0 if ok else 3)
_, status = os.waitpid(pid, 0)
assert os.waitstatus_to_exitcode(status) == 0, status
assert lease.release() is True
marker.write_text("ok")
"""


def spawn(script: str, *args: str, home: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-W", "ignore", "-c", script, *args],
        env=clean_env(home),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_file(path: Path, seconds: float = 60.0) -> None:
    wait_until(f"{path.name} to appear", path.exists, seconds)


def finish(child: subprocess.Popen[str], timeout: float = 60.0) -> tuple[int, str]:
    try:
        out, err = child.communicate(timeout=timeout)
    finally:
        if child.poll() is None:  # only the process this test started
            child.kill()
            child.communicate(timeout=30)
    return child.returncode, err


def test_kill_9_of_the_holder_then_takeover(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):  # create the store before the child races
        pass
    marker = tmp_path / "held"
    child = spawn(HOLDER, str(d), str(marker), home=tmp_path)
    try:
        wait_file(marker)
        assert int(marker.read_text()) == child.pid
        # Every instant below derives from the expiry the holder recorded (never from this
        # process's wall clock), so a slow machine cannot move a probe across a boundary.
        alive_expiry = recorded_expiry(d)
        # alive: expired by the clock, never taken over
        with Store.open(d, now=alive_expiry + timedelta(hours=1)) as s:
            assert leases.try_acquire(s, "refresh", "main", heartbeat=False) is None
        child.kill()  # exactly the process this test started
        child.wait(timeout=30)
        expiry = recorded_expiry(d)  # fixed now: nothing renews it any more
        # dead, but the lease has not expired yet: still held
        with Store.open(d, now=expiry - timedelta(seconds=1)) as s:
            assert leases.try_acquire(s, "refresh", "main", heartbeat=False) is None
        # dead, expired, but inside the takeover grace: still held
        with Store.open(d, now=expiry + timedelta(seconds=leases.TAKEOVER_GRACE_S - 1)) as s:
            assert leases.try_acquire(s, "refresh", "main", heartbeat=False) is None
        later = expiry + timedelta(seconds=leases.TAKEOVER_GRACE_S + 5)
        with Store.open(d, now=later) as s:
            lease = leases.try_acquire(s, "refresh", "main", heartbeat=False)
        assert lease is not None and lease.took_over
        assert row(d)[0] == os.getpid()  # type: ignore[index]
        lease.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
        for pipe in (child.stdout, child.stderr):
            if pipe:
                pipe.close()


@pytest.mark.parametrize("n", [2, 3])
@pytest.mark.parametrize("expired_holder", [False, True])
def test_n_processes_contend_and_exactly_one_wins(
    tmp_path: Path, n: int, expired_holder: bool
) -> None:
    d = state(tmp_path)
    if expired_holder:
        seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=datetime(2020, 1, 1, tzinfo=UTC))
    else:
        with Store.open(d, now=NOW):
            pass
    go, stop = tmp_path / "go", tmp_path / "stop"
    outs = [tmp_path / f"out{i}" for i in range(n)]
    kids = [spawn(CONTENDER, str(d), str(go), str(o), str(stop), home=tmp_path) for o in outs]
    try:
        go.write_text("")
        for o in outs:
            wait_file(o)
        results = sorted(o.read_text() for o in outs)
        assert results == ["lost"] * (n - 1) + ["won"]
        # exactly one row, held by the winner
        with sqlite3.connect(d / "state.db") as db:
            holders = [r[0] for r in db.execute("SELECT holder_pid FROM leases")]
        assert len(holders) == 1 and holders[0] in {k.pid for k in kids}
        stop.write_text("")
        for k in kids:
            code, err = finish(k)
            assert code == 0, err
    finally:
        for k in kids:
            if k.poll() is None:
                k.kill()
                k.wait(timeout=30)
    assert row(d) is None  # the winner released it


@pytest.mark.parametrize(("sig", "code"), [("SIGTERM", 143), ("SIGINT", 130)])
def test_a_signal_releases_the_lease_and_exits_with_the_signal_code(
    tmp_path: Path, sig: str, code: int
) -> None:
    import signal as signal_module

    d = state(tmp_path)
    marker = tmp_path / "held"
    child = spawn(SIGNALLED, str(d), str(marker), home=tmp_path)
    try:
        wait_file(marker)
        assert row(d) is not None
        child.send_signal(getattr(signal_module, sig))
        got, err = finish(child)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
    assert got == code, err
    assert row(d) is None


def test_a_forked_child_never_heartbeats_or_releases(tmp_path: Path) -> None:
    d = state(tmp_path)
    marker = tmp_path / "ok"
    child = spawn(FORKER, str(d), str(marker), home=tmp_path)
    code, err = finish(child)
    assert code == 0, err
    assert marker.read_text() == "ok"
    assert row(d) is None


# --- review round 1 -----------------------------------------------------------------------------


def fail_store_open_once(monkeypatch: pytest.MonkeyPatch, times: int = 1) -> None:
    real = Store.open
    calls = {"n": 0}

    def flaky(*a: object, **kw: object) -> Store:
        calls["n"] += 1
        if calls["n"] <= times:
            raise TqError("unavailable", "busy", reason="contended")
        return real(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(Store, "open", staticmethod(flaky))


def test_a_failed_release_can_be_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = state(tmp_path)
    lease = acquire(d, NOW)
    assert lease is not None
    fail_store_open_once(monkeypatch)
    with pytest.raises(TqError):
        lease.release()
    assert row(d) is not None
    assert lease.release() is True
    assert row(d) is None


def test_held_retries_a_failed_release_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s:
        with leases.held(s, "refresh", "main", heartbeat=False) as got:
            assert got is not None
            fail_store_open_once(monkeypatch)
    assert row(d) is None
    assert got.last_beat_error is None


def test_held_records_a_release_that_fails_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s:
        with leases.held(s, "refresh", "main", heartbeat=False) as got:
            assert got is not None
            fail_store_open_once(monkeypatch, times=2)
    assert row(d) is not None
    assert got.last_beat_error == "release"


def test_an_interrupt_after_the_heartbeat_starts_releases_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    real = leases.Lease.start_heartbeat

    def start_then_interrupt(self: leases.Lease) -> None:
        real(self)
        raise KeyboardInterrupt

    monkeypatch.setattr(leases.Lease, "start_heartbeat", start_then_interrupt)
    with Store.open(d, now=NOW) as s:
        with pytest.raises(KeyboardInterrupt), leases.held(s, "refresh", "main", heartbeat_s=0.02):
            pytest.fail("the block must not run")
    assert row(d) is None
    wait_until(
        "the heartbeat thread to end",
        lambda: not [t for t in threading.enumerate() if t.name.startswith("ticket-queue-lease")],
    )


@pytest.mark.parametrize("bad", ["", "garbage", "0", "2026-11-29 12:00:00", "2026-13-45T99:00:00Z"])
def test_an_unparseable_expiry_is_taken_over_only_from_a_dead_holder(
    tmp_path: Path, bad: str
) -> None:
    start = leases.process_start(os.getpid())
    if start is None or start == leases.UNKNOWN_START:
        pytest.skip("needs /proc")
    live = state(tmp_path / "live")
    seed(live, pid=os.getpid(), start=start, expires=NOW)
    with Store.open(live, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET expires_at = ?", (bad,))
    assert acquire(live, NOW) is None
    dead = state(tmp_path / "dead")
    seed(dead, pid=dead_pid(tmp_path), start="gone:1", expires=NOW)
    with Store.open(dead, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET expires_at = ?", (bad,))
    assert acquire(dead, NOW) is not None


BAD_EXPIRIES = ["", "garbage", "0", "2026-11-29 12:00:00", "2026-13-45T99:00:00Z"]


@pytest.mark.parametrize("bad", BAD_EXPIRIES)
def test_an_unparseable_expiry_of_an_unverifiable_holder_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    d = state(tmp_path)
    monkeypatch.setattr(leases, "proc_available", lambda: False)
    seed(d, pid=os.getpid(), start="unknown", expires=NOW)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET expires_at = ?", (bad,))
    assert acquire(d, at(10_000)) is None


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
@pytest.mark.parametrize("bad", BAD_EXPIRIES)
def test_an_unparseable_expiry_of_a_live_holder_recorded_unknown_is_kept(
    tmp_path: Path, bad: str
) -> None:
    d = state(tmp_path)
    seed(d, pid=os.getpid(), start=leases.UNKNOWN_START, expires=NOW)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute("UPDATE leases SET expires_at = ?", (bad,))
    assert acquire(d, at(10_000)) is None


# --- a dead holder's stepped-ahead expiry -------------------------------------------------------


def test_a_dead_holder_with_an_expiry_far_ahead_is_taken_over(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=NOW + timedelta(days=1))
    taken = acquire(d, NOW)
    assert taken is not None and taken.took_over


def test_a_dead_holder_with_a_sane_expiry_is_not_taken_over_early(tmp_path: Path) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=at(leases.LEASE_TTL_S))
    assert acquire(d, NOW) is None
    seed_far = state(tmp_path / "edge")
    seed(seed_far, pid=dead_pid(tmp_path), start="gone:1", expires=at(2 * leases.LEASE_TTL_S))
    assert acquire(seed_far, NOW) is None  # exactly two TTLs ahead is still sane


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_a_live_holder_with_an_expiry_far_ahead_is_not_taken_over(tmp_path: Path) -> None:
    d = state(tmp_path)
    start = leases.process_start(os.getpid())
    assert start is not None
    seed(d, pid=os.getpid(), start=start, expires=NOW + timedelta(days=1))
    assert acquire(d, NOW) is None


def test_an_unknown_holder_with_an_expiry_far_ahead_is_not_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    monkeypatch.setattr(leases, "proc_available", lambda: False)
    seed(d, pid=os.getpid(), start="unknown", expires=NOW + timedelta(days=1))
    assert acquire(d, NOW) is None


def test_an_interrupt_right_after_the_write_commits_deletes_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    real = Store.write
    calls = {"n": 0}

    class Interrupting:
        def __init__(self, inner: object) -> None:
            self.inner = inner

        def __enter__(self) -> object:
            return self.inner.__enter__()  # type: ignore[attr-defined]

        def __exit__(self, *exc: object) -> object:
            out = self.inner.__exit__(*exc)  # type: ignore[attr-defined]
            if calls["n"] == 1 and exc[0] is None:
                raise KeyboardInterrupt
            return out

    def write(self: Store) -> object:
        calls["n"] += 1
        return Interrupting(real(self)) if calls["n"] == 1 else real(self)

    monkeypatch.setattr(Store, "write", write)
    with Store.open(d, now=NOW) as s, pytest.raises(KeyboardInterrupt):
        leases.try_acquire(s, "refresh", "main", heartbeat=False)
    assert row(d) is None


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
@pytest.mark.parametrize("err", [errno.EMFILE, errno.EACCES, errno.EIO])
def test_an_unreadable_proc_entry_is_unknown_not_dead(
    err: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.read_bytes

    def deny(self: Path) -> bytes:
        if str(self) == f"/proc/{os.getpid()}/stat":
            raise OSError(err, "denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", deny)
    assert leases.holder_state(os.getpid(), "someboot:1") == "unknown"
    assert leases.holder_state(os.getpid(), leases.UNKNOWN_START) == "unknown"


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_a_missing_proc_entry_is_dead() -> None:
    assert leases.holder_state(2**31 - 1, "someboot:1") == "dead"


@pytest.mark.skipif(not leases.proc_available(), reason="needs /proc")
def test_an_unreadable_holder_is_taken_over_by_expiry_plus_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    seed(d, pid=os.getpid(), start="someboot:1", expires=at(0))
    real = Path.read_bytes

    def deny(self: Path) -> bytes:
        if str(self) == f"/proc/{os.getpid()}/stat":
            raise PermissionError(errno.EACCES, "denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", deny)
    assert acquire(d, at(leases.TAKEOVER_GRACE_S)) is None
    assert acquire(d, at(leases.TAKEOVER_GRACE_S + 1)) is not None


def test_a_failed_boot_id_read_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leases, "_boot", None)
    real = Path.read_text

    def broken(self: Path, *a: object, **kw: object) -> str:
        if str(self) == "/proc/sys/kernel/random/boot_id":
            raise OSError(errno.EMFILE, "too many open files")
        return real(self, *a, **kw)  # type: ignore[arg-type]

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", broken)
        assert leases._boot_id() == "noboot"
    if Path("/proc/sys/kernel/random/boot_id").exists():
        assert leases._boot_id() != "noboot"
