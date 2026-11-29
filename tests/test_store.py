"""The store: private state directory, migrations, transactions, the seq counter."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ticket_queue import logs, statedir, store
from ticket_queue.exitcodes import TqError, envelope
from ticket_queue.logs import LogFile
from ticket_queue.store import Store

from .helpers import clean_env

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
DATA_MODEL_TABLES = {
    "meta",
    "tickets",
    "board_members",
    "aliases",
    "accounts",
    "boards",
    "claims",
    "ticket_state",
    "pins",
    "skips",
    "rerank_results",
    "rerank_runs",
    "events",
    "leases",
}


def state(tmp_path: Path) -> Path:
    return tmp_path / "state" / "ticket-queue"


def mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def user_version(path: Path) -> int:
    with sqlite3.connect(path) as db:
        return int(db.execute("PRAGMA user_version").fetchone()[0])


def tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows}


def run_child(script: str, *args: str, home: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", script, *args],
        env=clean_env(home),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_for(path: Path, seconds: float = 60.0) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.01)


# --- the state directory --------------------------------------------------------------------------


def test_state_directory_follows_xdg_state_home() -> None:
    assert statedir.state_directory({"XDG_STATE_HOME": "/abs", "HOME": "/h"}) == Path(
        "/abs/ticket-queue"
    )
    assert statedir.state_directory({"XDG_STATE_HOME": "rel", "HOME": "/h"}) == Path(
        "/h/.local/state/ticket-queue"
    )
    assert statedir.state_directory({"HOME": "/h"}) == Path("/h/.local/state/ticket-queue")


def test_the_log_uses_the_same_state_directory(tmp_path: Path) -> None:
    assert logs.default_directory() == statedir.state_directory()
    # the autouse isolation points the state directory into the test's own home
    assert str(statedir.state_directory()).startswith(os.environ["HOME"])


# --- creation and modes ---------------------------------------------------------------------------


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_first_open_creates_private_files(tmp_path: Path, umask: int) -> None:
    old = os.umask(umask)
    try:
        d = state(tmp_path)
        with Store.open(d, now=NOW) as s:
            with s.write() as tx:
                tx.set_meta("probe", "1")
        assert mode(d) == 0o700
        assert mode(d / "state.db") == 0o600
        for side in ("state.db-wal", "state.db-shm"):
            if (d / side).exists():
                assert mode(d / side) == 0o600
    finally:
        os.umask(old)


def test_open_creates_every_table_of_the_data_model(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    assert DATA_MODEL_TABLES <= tables(d / "state.db")
    assert user_version(d / "state.db") == store.SCHEMA_VERSION


def test_connection_settings(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        with s.read() as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
            assert conn.execute("PRAGMA trusted_schema").fetchone()[0] == 0


def test_reopen_keeps_data_and_does_not_migrate_again(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.set_meta("hidden.hash", "abc")
        tx.next_seq()
    with Store.open(d, now=NOW) as s, s.read() as conn:
        assert store.get_meta(conn, "hidden.hash") == "abc"
        assert store.get_meta(conn, "seq") == "1"
    assert user_version(d / "state.db") == store.SCHEMA_VERSION


def test_an_existing_empty_private_file_is_migrated(tmp_path: Path) -> None:
    d = state(tmp_path)
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    fd = os.open(d / "state.db", os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with Store.open(d, now=NOW):
        pass
    assert DATA_MODEL_TABLES <= tables(d / "state.db")


# --- refusals: modes, owners, links ---------------------------------------------------------------


def test_a_looser_directory_mode_is_refused_not_corrected(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    os.chmod(d, 0o755)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert (e.value.code, e.value.reason) == ("invalid_argument", "unsafe_path")
    assert mode(d) == 0o755  # not silently changed


@pytest.mark.parametrize("bad", [0o644, 0o660, 0o604, 0o400, 0o640])
def test_a_database_file_that_is_not_exactly_0600_is_refused(tmp_path: Path, bad: int) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    os.chmod(d / "state.db", bad)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"


def test_a_symlinked_database_is_refused(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    real = tmp_path / "elsewhere.db"
    os.rename(d / "state.db", real)
    os.symlink(real, d / "state.db")
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"


def test_a_symlinked_state_directory_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    d = state(tmp_path)
    d.parent.mkdir(parents=True)
    os.symlink(real, d)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"
    assert not (real / "state.db").exists()


def test_a_hard_linked_database_is_refused(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    os.link(d / "state.db", tmp_path / "second-name")
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path" and "hard link" in e.value.message


def test_a_database_owned_by_someone_else_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path" and "owned" in e.value.message


def test_a_non_regular_database_is_refused(tmp_path: Path) -> None:
    d = state(tmp_path)
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    os.mkfifo(d / "state.db", 0o600)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_a_symlinked_sidecar_is_refused(tmp_path: Path, suffix: str) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    target = tmp_path / "victim"
    target.write_text("keep")
    os.symlink(target, d / f"state.db{suffix}")
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"
    assert target.read_text() == "keep"


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_a_loose_sidecar_is_refused(tmp_path: Path, suffix: str) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    side = d / f"state.db{suffix}"
    side.write_bytes(b"")
    os.chmod(side, 0o644)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"


# --- unreadable stores ----------------------------------------------------------------------------


def make_file(tmp_path: Path, data: bytes) -> Path:
    d = state(tmp_path)
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    p = d / "state.db"
    p.write_bytes(data)
    os.chmod(p, 0o600)
    return d


def test_a_garbage_file_exits_12_with_a_hint_and_no_content(tmp_path: Path) -> None:
    d = make_file(tmp_path, b"SECRET-TICKET-TEXT " * 100)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    err = e.value
    assert (err.code, err.exit_code) == ("unavailable", 12)
    assert err.reason is None
    assert "hint" in err.message.lower() and "state.db" in err.message
    assert "SECRET" not in err.message and "SECRET" not in str(envelope(err))
    assert (d / "state.db").read_bytes().startswith(b"SECRET-TICKET-TEXT")  # left untouched


def test_a_truncated_header_is_unreadable(tmp_path: Path) -> None:
    d = make_file(tmp_path, b"SQLite format 3\x00" + b"\xff" * 50)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.exit_code == 12 and "hint" in e.value.message.lower()


def test_a_foreign_sqlite_database_is_unreadable_and_not_modified(tmp_path: Path) -> None:
    d = state(tmp_path)
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    p = d / "state.db"
    with sqlite3.connect(p) as db:
        db.execute("CREATE TABLE other (x)")
    os.chmod(p, 0o600)
    before = p.read_bytes()
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.exit_code == 12 and "hint" in e.value.message.lower()
    assert p.read_bytes() == before


def test_a_zeroed_database_page_is_unreadable(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    assert not (d / "state.db-wal").exists()  # the last close checkpointed and removed it
    with open(d / "state.db", "r+b") as f:
        f.write(b"\x00" * 4096)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.exit_code == 12 and "hint" in e.value.message.lower()


# --- migrations -----------------------------------------------------------------------------------


def test_a_newer_schema_is_refused_and_left_alone(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    p = d / "state.db"
    with sqlite3.connect(p) as db:
        db.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 1}")
    before_version = user_version(p)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert (e.value.code, e.value.exit_code) == ("schema_newer", 12)
    assert str(store.SCHEMA_VERSION + 1) in e.value.message
    assert user_version(p) == before_version


def test_migrating_up_keeps_data_and_is_additive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.conn.execute(
            "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
            "VALUES ('s', 'a', 'A', 't')"
        )
    v2 = (*store.MIGRATIONS, (store.SCHEMA_VERSION + 1, ("ALTER TABLE accounts ADD COLUMN email",)))
    monkeypatch.setattr(store, "MIGRATIONS", v2)
    monkeypatch.setattr(store, "SCHEMA_VERSION", store.SCHEMA_VERSION + 1)
    with Store.open(d, now=NOW) as s, s.read() as conn:
        row = conn.execute("SELECT display_name, email FROM accounts").fetchone()
    assert tuple(row) == ("A", None)
    assert user_version(d / "state.db") == store.SCHEMA_VERSION


def test_migrations_are_numbered_without_gaps() -> None:
    assert [v for v, _ in store.MIGRATIONS] == list(range(1, len(store.MIGRATIONS) + 1))
    assert store.SCHEMA_VERSION == len(store.MIGRATIONS)


def test_a_failing_migration_rolls_back_every_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    bad = (
        store.SCHEMA_VERSION + 1,
        ("CREATE TABLE half_done (x)", "ALTER TABLE no_such_table ADD COLUMN y"),
    )
    monkeypatch.setattr(store, "MIGRATIONS", (*store.MIGRATIONS, bad))
    monkeypatch.setattr(store, "SCHEMA_VERSION", store.SCHEMA_VERSION + 1)
    with pytest.raises(sqlite3.Error):
        Store.open(d, now=NOW)
    monkeypatch.undo()
    assert "half_done" not in tables(d / "state.db")
    assert user_version(d / "state.db") == store.SCHEMA_VERSION


KILLED_MIGRATION = """
import sys, time
from pathlib import Path
from ticket_queue import store
d, marker = Path(sys.argv[1]), Path(sys.argv[2])
def slow(conn):
    conn.execute("INSERT INTO meta(key, value) VALUES ('half', 'done')")
    marker.write_text("in-transaction")
    time.sleep(120)
step = (store.SCHEMA_VERSION + 1, ("ALTER TABLE accounts ADD COLUMN email", slow))
store.MIGRATIONS = (*store.MIGRATIONS, step)
store.SCHEMA_VERSION += 1
store.Store.open(d)
"""


def test_a_migration_killed_midway_leaves_the_old_version_and_can_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    marker = tmp_path / "marker"
    child = run_child(KILLED_MIGRATION, str(d), str(marker), home=tmp_path)
    try:
        wait_for(marker)
        child.kill()  # exactly the process this test started
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
        for pipe in (child.stdout, child.stderr):
            if pipe:
                pipe.close()
    assert user_version(d / "state.db") == store.SCHEMA_VERSION
    with sqlite3.connect(d / "state.db") as db:
        cols = [r[1] for r in db.execute("PRAGMA table_info(accounts)")]
        assert "email" not in cols
        assert db.execute("SELECT count(*) FROM meta WHERE key = 'half'").fetchone()[0] == 0
    v2 = (*store.MIGRATIONS, (store.SCHEMA_VERSION + 1, ("ALTER TABLE accounts ADD COLUMN email",)))
    monkeypatch.setattr(store, "MIGRATIONS", v2)
    monkeypatch.setattr(store, "SCHEMA_VERSION", store.SCHEMA_VERSION + 1)
    with Store.open(d, now=NOW):  # the killed holder's lock is gone: no wait, no corruption
        pass
    assert "email" in [
        r[1] for r in sqlite3.connect(d / "state.db").execute("PRAGMA table_info(accounts)")
    ]


# --- transactions ---------------------------------------------------------------------------------


def test_a_write_that_raises_is_rolled_back(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        with pytest.raises(KeyError), s.write() as tx:
            tx.set_meta("k", "v")
            raise KeyError("boom")
        with s.read() as conn:
            assert store.get_meta(conn, "k") is None


def test_a_write_commits_and_a_reader_sees_it(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        with s.write() as tx:
            tx.set_meta("k", "v")
        with s.read() as conn:
            assert store.get_meta(conn, "k") == "v"


def test_transactions_do_not_nest(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        with s.write():
            with pytest.raises(RuntimeError):
                with s.write():
                    pass
            with pytest.raises(RuntimeError):
                with s.read():
                    pass
        with s.read():
            with pytest.raises(RuntimeError):
                with s.write():
                    pass
        with s.write():  # still usable after the refusals
            pass


def test_the_connection_is_closed_for_use_after_close(tmp_path: Path) -> None:
    s = Store.open(state(tmp_path), now=NOW)
    s.close()
    s.close()  # idempotent
    with pytest.raises(RuntimeError):
        with s.read():
            pass


def test_one_now_per_store(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        assert s.now == NOW
        time.sleep(0.01)
        assert s.now == NOW
    with Store.open(state(tmp_path)) as s2:
        assert s2.now.tzinfo is UTC
        assert abs((datetime.now(UTC) - s2.now).total_seconds()) < 60
    assert store.format_ts(NOW) == "2026-11-29T12:00:00Z"


def test_a_naive_now_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Store.open(state(tmp_path), now=datetime(2026, 1, 1))


# --- snapshots and contention (real processes) ----------------------------------------------------

WRITER = """
import sys
from pathlib import Path
from ticket_queue.store import Store
with Store.open(Path(sys.argv[1])) as s, s.write() as tx:
    tx.set_meta("k", sys.argv[2])
"""


def test_a_read_command_sees_one_snapshot_while_a_writer_commits(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s:
        with s.write() as tx:
            tx.set_meta("k", "before")
        with s.read() as conn:
            assert store.get_meta(conn, "k") == "before"
            child = run_child(WRITER, str(d), "after", home=tmp_path)
            out, err = child.communicate(timeout=120)
            assert child.returncode == 0, err  # the writer was not blocked by the open reader
            assert store.get_meta(conn, "k") == "before"  # same snapshot
            assert conn.execute("SELECT count(*) FROM meta WHERE key = 'k'").fetchone()[0] == 1
        with s.read() as conn:
            assert store.get_meta(conn, "k") == "after"  # a new read command sees the commit


HOLDER = """
import sys, time
from pathlib import Path
from ticket_queue.store import Store
d, marker = Path(sys.argv[1]), Path(sys.argv[2])
with Store.open(d) as s, s.write() as tx:
    tx.set_meta("held", "1")
    marker.write_text("held")
    time.sleep(120)
"""


def test_a_second_writer_gets_contended_and_readers_never_wait(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.set_meta("k", "v")
    marker = tmp_path / "held"
    child = run_child(HOLDER, str(d), str(marker), home=tmp_path)
    try:
        wait_for(marker)
        with Store.open(d, now=NOW, busy_timeout_ms=200) as s:
            started = time.monotonic()
            with s.read() as conn:  # WAL: the reader does not wait for the writer
                assert store.get_meta(conn, "k") == "v"
                assert store.get_meta(conn, "held") is None  # uncommitted
            assert time.monotonic() - started < 2
            with pytest.raises(TqError) as e, s.write():
                pass
            assert (e.value.code, e.value.reason, e.value.exit_code) == (
                "unavailable",
                "contended",
                12,
            )
    finally:
        child.kill()  # exactly the process this test started
        child.wait(timeout=30)
        for pipe in (child.stdout, child.stderr):
            if pipe:
                pipe.close()
    with Store.open(d, now=NOW) as s, s.read() as conn:  # the killed holder committed nothing
        assert store.get_meta(conn, "held") is None


STRESS = """
import sys, time
from pathlib import Path
from ticket_queue.store import Store
from ticket_queue.logs import LogFile
d, n, go = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
while not go.exists():
    time.sleep(0.005)
log = LogFile(d, 10**9, 5)
with Store.open(d) as s:
    for i in range(n):
        with s.write() as tx:
            tx.append_log(log, {"event": "unpin", "actor": "auto:ticket-queue",
                "actor_source": "system", "decision_ids": [], "key": "ABC-1",
                "site": "main", "requested_keys": []})
            tx.next_seq()
"""


def test_concurrent_processes_open_a_fresh_store_and_share_one_seq_counter(
    tmp_path: Path,
) -> None:
    d = state(tmp_path)  # no directory yet: the processes race to create and migrate it
    go = tmp_path / "go"
    kids = [run_child(STRESS, str(d), "10", str(go), home=tmp_path) for _ in range(4)]
    try:
        go.write_text("go")
        results = [(k.communicate(timeout=300), k.returncode) for k in kids]
    finally:
        for k in kids:
            if k.poll() is None:
                k.kill()
                k.wait(timeout=30)
    for (_, err), rc in results:
        assert rc == 0, err
    # each iteration allocates two numbers from the one counter (a log line and an event)
    seqs = [r["seq"] for r in LogFile(d, 10**9, 5).records()]
    assert len(seqs) == 40 and len(set(seqs)) == 40 and seqs == sorted(seqs)
    with Store.open(d, now=NOW) as s, s.read() as conn:
        assert store.get_meta(conn, "seq") == "80"
    assert user_version(d / "state.db") == store.SCHEMA_VERSION
    assert mode(d) == 0o700 and mode(d / "state.db") == 0o600


# --- the seq counter and the log ------------------------------------------------------------------


def rec() -> dict[str, object]:
    return {
        "event": "unpin",
        "actor": "auto:ticket-queue",
        "actor_source": "system",
        "decision_ids": [],
        "key": "ABC-1",
        "site": "main",
        "requested_keys": [],
    }


def test_next_seq_counts_from_one_and_is_part_of_the_transaction(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        with s.write() as tx:
            assert [tx.next_seq(), tx.next_seq()] == [1, 2]
        with pytest.raises(KeyError), s.write() as tx:
            assert tx.next_seq() == 3
            raise KeyError("rolled back")
        with s.write() as tx:
            assert tx.next_seq() == 3  # the rolled-back number is free again


def test_append_log_uses_the_counter_as_floor_and_advances_it(tmp_path: Path) -> None:
    d = state(tmp_path)
    log = LogFile(d, 10**6, 3)
    with Store.open(d, now=NOW) as s:
        with s.write() as tx:
            tx.set_meta("seq", "10")
            record = tx.append_log(log, rec())
            assert record["seq"] == 11
            assert tx.next_seq() == 12  # outbox events share the counter
        with s.read() as conn:
            assert store.get_meta(conn, "seq") == "12"


def test_a_lost_log_does_not_reuse_a_seq(tmp_path: Path) -> None:
    d = state(tmp_path)
    log = LogFile(d, 10**6, 0)  # keep=0: nothing rotated survives
    with Store.open(d, now=NOW) as s:
        for _ in range(3):
            with s.write() as tx:
                tx.append_log(log, rec())
        os.unlink(d / "log.jsonl")
        with s.write() as tx:
            assert tx.append_log(log, rec())["seq"] == 4


def test_a_rolled_back_transaction_leaves_an_orphan_line_but_no_reuse(tmp_path: Path) -> None:
    d = state(tmp_path)
    log = LogFile(d, 10**6, 3)
    with Store.open(d, now=NOW) as s:
        with pytest.raises(KeyError), s.write() as tx:
            assert tx.append_log(log, rec())["seq"] == 1
            raise KeyError("rolled back")
        with s.read() as conn:
            assert store.get_meta(conn, "seq") == "0"
        with s.write() as tx:
            assert tx.append_log(log, rec())["seq"] == 2  # the tail scan covers the orphan
        assert [r["seq"] for r in log.records()] == [1, 2]


def test_append_log_refuses_a_log_in_another_directory(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s, s.write() as tx:
        with pytest.raises(ValueError):
            tx.append_log(LogFile(tmp_path / "other", 10**6, 3), rec())


def test_the_log_lock_is_taken_inside_the_store_lock_and_released_after(tmp_path: Path) -> None:
    """Lock order: store write lock first, then ``log.lock`` for the span of one append only."""
    import fcntl

    d = state(tmp_path)
    log = LogFile(d, 10**6, 3)
    with Store.open(d, now=NOW) as s, s.write() as tx:
        tx.append_log(log, rec())
        fd = os.open(d / "log.lock", os.O_RDWR)
        try:  # append has returned: log.lock is free while the store lock is still held
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


def test_meta_values_are_text_and_replaced(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s:
        with s.write() as tx:
            tx.set_meta(store.META_HIDDEN_HASH, "h1")
            tx.set_meta(store.META_HIDDEN_HASH, "h2")
            assert tx.get_meta(store.META_HIDDEN_HASH) == "h2"
            assert tx.get_meta("absent") is None
            with pytest.raises(TypeError):
                tx.set_meta("k", 5)  # type: ignore[arg-type]
        assert store.META_HIDDEN_HASH == "hidden.hash"
