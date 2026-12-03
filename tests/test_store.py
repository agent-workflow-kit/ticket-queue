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
from typing import Any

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


def test_the_log_uses_the_same_state_directory() -> None:
    assert logs.default_directory() == statedir.state_directory()


def test_the_default_state_directory_is_inside_the_isolated_home() -> None:
    # the autouse isolation points HOME and XDG_STATE_HOME at the test's own directory
    home = Path(os.environ["HOME"])
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else home / ".local" / "state"
    assert statedir.state_directory() == base / "ticket-queue"
    assert statedir.state_directory().is_relative_to(home)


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
def test_a_hard_linked_sidecar_is_refused(tmp_path: Path, suffix: str) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.chmod(victim, 0o600)
    os.link(victim, d / f"state.db{suffix}")
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path" and "hard link" in e.value.message
    assert victim.read_text() == "keep"


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_a_sidecar_unlinked_by_a_closing_process_during_the_check_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    # Issue #106: the last connection to close deletes -wal and -shm. A stat by name that loses
    # the race with that unlink returns the inode with st_nlink == 0 (observed on ext4, 4
    # processes opening and closing one store). Such a file has no name any more: not a hard
    # link, and nothing to check. The stat result is forged here because the window between the
    # name lookup and the attribute read cannot be hit deterministically with real files.
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    side = d / f"state.db{suffix}"
    side.write_bytes(b"")
    os.chmod(side, 0o600)
    real = os.stat
    forged: list[str] = []

    def racing(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real(path, *args, **kwargs)
        if path == f"state.db{suffix}":
            forged.append(path)
            fields = list(result)
            fields[3] = 0  # st_nlink
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "stat", racing)
    with Store.open(d, now=NOW):
        pass
    assert forged  # the forgery fired, so the nlink 0 branch was really exercised


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_a_file_created_in_place_of_the_unlinked_sidecar_is_checked_by_the_closing_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    # Issue #106: the first check skips the sidecar (nlink 0); a hard-linked file that appears in
    # its place before the closing pass must still be refused.
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    side = d / f"state.db{suffix}"
    side.write_bytes(b"")
    os.chmod(side, 0o600)
    victim = tmp_path / "victim"
    real = os.stat
    calls: list[str] = []

    def racing(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if path == f"state.db{suffix}" and not calls:
            calls.append(path)
            result = real(path, *args, **kwargs)
            os.link(side, victim)  # the "new" file now has a second name
            fields = list(result)
            fields[3] = 0
            return os.stat_result(fields)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", racing)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert calls  # the first check was skipped by the forgery
    assert e.value.reason == "unsafe_path" and "more than one hard link" in e.value.message


def test_a_database_with_no_link_count_left_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # state.db is never deleted by SQLite: a link count of 0 on it is not a benign race
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    real = os.stat
    forged: list[str] = []

    def racing(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real(path, *args, **kwargs)
        if path == "state.db":
            forged.append(path)
            fields = list(result)
            fields[3] = 0
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "stat", racing)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert forged
    assert e.value.reason == "unsafe_path"


@pytest.mark.parametrize("bad", [0o644, 0o700, 0o400])
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_a_sidecar_that_is_not_exactly_0600_is_refused(
    tmp_path: Path, suffix: str, bad: int
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    side = d / f"state.db{suffix}"
    side.write_bytes(b"")
    os.chmod(side, bad)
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


def foreign_db(tmp_path: Path, *, app: int, version: int, ddl: tuple[str, ...] = ()) -> Path:
    d = state(tmp_path)
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    p = d / "state.db"
    db = sqlite3.connect(p, isolation_level=None)
    try:
        for statement in ddl:
            db.execute(statement)
        db.execute(f"PRAGMA application_id = {app}")
        db.execute(f"PRAGMA user_version = {version}")
    finally:
        db.close()
    os.chmod(p, 0o600)
    return d


@pytest.mark.parametrize(
    ("app", "version", "ddl"),
    [
        (0, 1, ("CREATE TABLE other (x)",)),
        (0, 1, ()),
        (store.APPLICATION_ID, 1, ()),
        (store.APPLICATION_ID, 1, ("CREATE TABLE other (x)",)),
        (0x1234, 5, ("CREATE TABLE other (x)",)),
        (0x1234, 99, ("CREATE TABLE other (x)",)),
        (0, 99, ("CREATE TABLE other (x)",)),
        (0x1234, 0, ()),
    ],
)
def test_a_file_that_is_not_our_store_is_unavailable_never_schema_newer(
    tmp_path: Path, app: int, version: int, ddl: tuple[str, ...]
) -> None:
    d = foreign_db(tmp_path, app=app, version=version, ddl=ddl)
    p = d / "state.db"
    before = p.read_bytes()
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert (e.value.code, e.value.exit_code) == ("unavailable", 12)
    assert "hint" in e.value.message.lower()
    assert p.read_bytes() == before  # never migrated or written


def test_our_store_with_a_table_missing_is_unreadable(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    with sqlite3.connect(d / "state.db", isolation_level=None) as db:
        db.execute("DROP TABLE events")
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert (e.value.code, e.value.exit_code) == ("unavailable", 12)


def test_our_store_without_its_seq_row_is_unreadable(tmp_path: Path) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    with sqlite3.connect(d / "state.db", isolation_level=None) as db:
        db.execute("DELETE FROM meta WHERE key = 'seq'")
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.code == "unavailable"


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
    before = p.read_bytes()
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert (e.value.code, e.value.exit_code) == ("schema_newer", 12)
    assert str(store.SCHEMA_VERSION + 1) in e.value.message
    assert user_version(p) == before_version
    assert p.read_bytes() == before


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
    with monkeypatch.context() as m:
        m.setattr(store, "MIGRATIONS", (*store.MIGRATIONS, bad))
        m.setattr(store, "SCHEMA_VERSION", store.SCHEMA_VERSION + 1)
        with pytest.raises(sqlite3.Error):
            Store.open(d, now=NOW)
    assert "half_done" not in tables(d / "state.db")
    assert user_version(d / "state.db") == store.SCHEMA_VERSION


KILLED_MIGRATION = """
import sys, time
from pathlib import Path
from typing import Any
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
from typing import Any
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
from typing import Any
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
            # WAL: the reader does not wait for the writer. (No elapsed-time window: a reader that
            # did wait would hit the 200 ms busy timeout and raise, which fails this test.)
            with s.read() as conn:
                assert store.get_meta(conn, "k") == "v"
                assert store.get_meta(conn, "held") is None  # uncommitted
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
from typing import Any
from ticket_queue.store import Store
from ticket_queue.logs import LogFile
d, n, go, ready = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
ready.write_text("ready")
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
    readies = [tmp_path / f"ready-{i}" for i in range(4)]
    kids = [run_child(STRESS, str(d), "10", str(go), str(r), home=tmp_path) for r in readies]
    try:
        for r in readies:  # all four are up and waiting before any starts: they really overlap
            wait_for(r)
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


OPEN_ONCE = """
import sys
from pathlib import Path
from ticket_queue.store import Store
Store.open(Path(sys.argv[1]), busy_timeout_ms=300).close()
"""


def _open_while_another_process_migrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, between_pragmas: bool
) -> Path:
    """Open a fresh store while a second process opens (and so migrates) the same directory in the
    middle of the first one's header probes. No timing: the hook waits for that process to exit.
    With one read snapshot it cannot commit meanwhile and gives up on its short busy timeout."""
    d = state(tmp_path)
    fired = False
    real = store._version

    def hook() -> None:
        nonlocal fired
        if fired:
            return
        fired = True
        other = run_child(OPEN_ONCE, str(d), home=tmp_path)
        try:
            other.communicate(timeout=120)
        finally:
            if other.poll() is None:
                other.kill()  # exactly the process this test started
                other.wait(timeout=30)

    def version(conn: sqlite3.Connection) -> tuple[int, int]:
        if not between_pragmas:
            result = real(conn)
            hook()
            return result
        app = int(conn.execute("PRAGMA application_id").fetchone()[0])
        hook()
        return app, int(conn.execute("PRAGMA user_version").fetchone()[0])

    monkeypatch.setattr(store, "_version", version)
    with Store.open(d, now=NOW) as s, s.read() as conn:
        assert store.get_meta(conn, "seq") == "0"
    monkeypatch.undo()
    assert user_version(d / "state.db") == store.SCHEMA_VERSION
    return d


def test_a_migration_between_the_two_header_pragmas_does_not_make_the_store_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_while_another_process_migrates(tmp_path, monkeypatch, between_pragmas=True)


def test_a_migration_between_the_header_and_the_table_probe_does_not_make_the_store_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_while_another_process_migrates(tmp_path, monkeypatch, between_pragmas=False)


def test_a_busy_probe_inside_the_snapshot_is_rolled_back_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = store._version
    calls: list[bool] = []

    def version(conn: sqlite3.Connection) -> tuple[int, int]:
        calls.append(conn.in_transaction)
        if len(calls) == 1:
            exc = sqlite3.OperationalError("database is locked")
            exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise exc
        return real(conn)

    monkeypatch.setattr(store, "_version", version)
    d = state(tmp_path)
    with Store.open(d, now=NOW) as s, s.read() as conn:
        assert store.get_meta(conn, "seq") == "0"
    assert calls[:2] == [True, True]  # the probes run in the read transaction, then again
    assert user_version(d / "state.db") == store.SCHEMA_VERSION


ONE_WRITE = """
import sys
from pathlib import Path
from ticket_queue.store import Store
with Store.open(Path(sys.argv[1])) as s:
    with s.write() as tx:
        tx.next_seq()
"""


def test_another_process_closing_its_store_leaves_the_wal_of_an_open_store(tmp_path: Path) -> None:
    # Closing any descriptor on state.db drops the process's SQLite lock on it (POSIX locks are
    # per process), so the process closing last would think it was alone and delete the WAL.
    d = state(tmp_path)
    with Store.open(d, now=NOW) as a:
        with a.write() as tx:
            assert tx.next_seq() == 1
        child = run_child(ONE_WRITE, str(d), home=tmp_path)
        try:
            _, err = child.communicate(timeout=120)
            assert child.returncode == 0, err
        finally:
            if child.poll() is None:
                child.kill()  # exactly the process this test started
                child.wait(timeout=30)
        assert (d / "state.db-wal").exists()  # A still holds the database open
        with a.write() as tx:
            assert tx.next_seq() == 3
    with Store.open(d, now=NOW) as s, s.read() as conn:
        assert store.get_meta(conn, "seq") == "3"


def _child_write(d: Path, tmp_path: Path) -> None:
    child = run_child(ONE_WRITE, str(d), home=tmp_path)
    try:
        _, err = child.communicate(timeout=120)
        assert child.returncode == 0, err
    finally:
        if child.poll() is None:
            child.kill()  # exactly the process this test started
            child.wait(timeout=30)


def test_closing_another_store_in_this_process_leaves_the_wal_of_an_open_store(
    tmp_path: Path,
) -> None:
    # B's descriptor close would drop A's POSIX locks too (they belong to the process)
    d = state(tmp_path)
    with Store.open(d, now=NOW) as a:
        with a.write() as tx:
            assert tx.next_seq() == 1
        Store.open(d, now=NOW).close()
        _child_write(d, tmp_path)
        assert (d / "state.db-wal").exists()
        with a.write() as tx:
            assert tx.next_seq() == 3
    with Store.open(d, now=NOW) as s, s.read() as conn:
        assert store.get_meta(conn, "seq") == "3"


def _held_for(d: Path) -> list[Any]:
    st = os.stat(d / "state.db")
    entry = store._HELD.get((st.st_dev, st.st_ino))
    return [] if entry is None else [entry]


def test_stores_on_one_file_share_one_descriptor_closed_with_the_last(tmp_path: Path) -> None:
    d = state(tmp_path)
    a = Store.open(d, now=NOW)
    b = Store.open(d, now=NOW)
    (entry,) = _held_for(d)
    assert entry.refs == 2
    fd = entry.fd
    a.close()
    (entry,) = _held_for(d)
    assert entry.refs == 1
    os.fstat(fd)  # still open
    b.close()
    assert _held_for(d) == []
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd")
def test_no_descriptor_of_ours_stays_on_state_db_after_every_store_closes(tmp_path: Path) -> None:
    d = state(tmp_path)
    Store.open(d, now=NOW).close()
    target = os.path.realpath(d / "state.db")

    def ours() -> list[str]:
        found = []
        for name in os.listdir("/proc/self/fd"):
            try:
                found.append(os.path.realpath(f"/proc/self/fd/{name}"))
            except OSError:
                pass
        return [p for p in found if p == target]

    assert ours() == []
    with Store.open(d, now=NOW), Store.open(d, now=NOW):
        assert ours()
    assert ours() == []


def test_a_failed_open_leaves_another_open_store_and_the_registry_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW) as a:
        with a.write() as tx:
            assert tx.next_seq() == 1
        (entry,) = _held_for(d)
        assert entry.refs == 1

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("boom")

        with monkeypatch.context() as m:
            m.setattr(store, "_prepare_retrying", boom)
            with pytest.raises(RuntimeError):
                Store.open(d, now=NOW)
        (entry,) = _held_for(d)
        assert entry.refs == 1
        _child_write(d, tmp_path)
        assert (d / "state.db-wal").exists()
        with a.write() as tx:
            assert tx.next_seq() == 3


def test_close_on_another_thread_keeps_the_connection_and_the_descriptor(tmp_path: Path) -> None:
    import threading

    d = state(tmp_path)
    s = Store.open(d, now=NOW)
    errors: list[BaseException] = []

    def closer() -> None:
        try:
            s.close()  # sqlite3 refuses a close from a thread other than the opener's
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=closer)
    t.start()
    t.join(timeout=30)
    assert len(errors) == 1 and isinstance(errors[0], sqlite3.ProgrammingError)
    # the connection is kept in the entry and the descriptor is NOT closed under it
    (entry,) = _held_for(d)
    assert entry.refs == 0 and len(entry.conns) == 1
    os.fstat(entry.fd)
    s.close()  # idempotent
    # closed on its own thread: nothing is left inconsistent once the next last reference goes
    fd = entry.fd
    entry.conns[0].close()
    Store.open(d, now=NOW).close()
    assert _held_for(d) == []
    with pytest.raises(OSError):
        os.fstat(fd)


DEADLOCK = """
import gc, os, sys
from pathlib import Path
from ticket_queue import store
from ticket_queue.store import Store

d = Path(sys.argv[1])
cyc = Store.open(d)
cyc.me = cyc  # a cycle: only the cyclic collector finalises it
del cyc
real_stat = os.stat
armed = [True]

def stat_then_collect(*args, **kwargs):
    if armed[0] and store._HELD_LOCK.locked():
        armed[0] = False
        gc.collect()  # finalises the cyclic Store while this thread holds the registry lock
    return real_stat(*args, **kwargs)

os.stat = stat_then_collect
s = Store.open(d)
os.stat = real_stat
print(len(store._PENDING_RELEASE))
s.close()
print(len(store._PENDING_RELEASE), len(store._HELD))
"""


def test_gc_finalising_a_store_under_the_registry_lock_does_not_deadlock(tmp_path: Path) -> None:
    d = state(tmp_path)
    child = run_child(DEADLOCK, str(d), home=tmp_path)
    try:
        out, err = child.communicate(timeout=60)  # a deadlock fails here instead of hanging
    except subprocess.TimeoutExpired:
        child.kill()  # exactly the process this test started
        child.wait(timeout=30)
        pytest.fail("Store.open deadlocked on the registry lock")
    assert child.returncode == 0, err
    assert out.split() == ["1", "0", "0"]  # deferred, then drained by the next operation


FORK = """
import os, signal, sys
from pathlib import Path
from ticket_queue import store
from ticket_queue.store import Store

d = Path(sys.argv[1])
store._HELD_LOCK.acquire()  # as if another thread held it at fork time
pid = os.fork()
if pid == 0:
    signal.alarm(30)
    try:
        Store.open(d).close()
    except BaseException:
        os._exit(1)
    os._exit(0)
_, status = os.waitpid(pid, 0)
print(os.waitstatus_to_exitcode(status))
"""


def test_a_forked_child_does_not_inherit_a_held_registry_lock(tmp_path: Path) -> None:
    child = run_child(FORK, str(state(tmp_path)), home=tmp_path)
    try:
        out, err = child.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        child.kill()  # exactly the process this test started
        child.wait(timeout=30)
        pytest.fail("the forked child hung")
    assert child.returncode == 0, err
    assert out.split() == ["0"]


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


# --- the file that was checked is the file that is opened -----------------------------------------


def _victim(tmp_path: Path) -> Path:
    victim = state(tmp_path) / "victim"
    victim.write_bytes(b"")
    os.chmod(victim, 0o600)
    return victim


def _assert_untouched(victim: Path) -> None:
    assert victim.stat().st_size == 0
    for suffix in store.SIDECARS:
        assert not Path(f"{victim}{suffix}").exists()


@pytest.mark.parametrize("how", ["rename", "unlink"])
def test_a_path_swapped_for_a_link_during_open_is_refused_and_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    victim = _victim(tmp_path)
    real_connect = sqlite3.connect

    def swapping(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        db = d / "state.db"
        if how == "rename":
            os.rename(db, d / "moved.db")
        else:
            os.unlink(db)
        os.symlink(victim, db)
        return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", swapping)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"
    _assert_untouched(victim)


def test_a_path_unlinked_and_recreated_as_a_regular_file_during_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the checked fd keeps the old inode allocated, so the new file cannot reuse its dev/ino
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    real_connect = sqlite3.connect

    def swapping(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        db = d / "state.db"
        os.unlink(db)
        db.write_bytes(b"different content")
        os.chmod(db, 0o600)
        return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", swapping)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"
    assert (d / "state.db").read_bytes() == b"different content"
    assert not (d / "state.db-wal").exists()


def test_a_path_swapped_for_another_regular_file_during_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = state(tmp_path)
    with Store.open(d, now=NOW):
        pass
    victim = _victim(tmp_path)
    real_connect = sqlite3.connect

    def swapping(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        os.rename(victim, d / "state.db")  # replaces the checked file with another regular one
        return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", swapping)
    with pytest.raises(TqError) as e:
        Store.open(d, now=NOW)
    assert e.value.reason == "unsafe_path"
    assert (d / "state.db").stat().st_size == 0 and not (d / "state.db-wal").exists()


# --- the shared counter never reuses an orphan line's number --------------------------------------


def test_next_seq_is_past_an_orphan_log_line_and_the_next_append_is_past_that(
    tmp_path: Path,
) -> None:
    d = state(tmp_path)
    log = LogFile(d, 10**6, 3)
    with Store.open(d, now=NOW) as s:
        with pytest.raises(KeyError), s.write() as tx:
            assert tx.append_log(log, rec())["seq"] == 1
            raise KeyError("rolled back")  # leaves an orphan line with seq 1
        with s.write() as tx:
            event_seq = tx.next_seq()
            assert event_seq == 2
            assert tx.append_log(log, rec())["seq"] == 3
        with s.write() as tx:
            assert tx.next_seq() == 4
    seqs = [r["seq"] for r in log.records()]
    assert seqs == [1, 3] and event_seq not in seqs


# --- the connection wait is bounded by one budget -------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Result:
    def __init__(self, row: tuple[object, ...]) -> None:
        self._row = row

    def fetchone(self) -> tuple[object, ...]:
        return self._row


class ConnProxy:
    """Delegates to a real connection; ``rules`` may intercept a statement."""

    def __init__(self, conn: sqlite3.Connection, rules: dict[str, object]) -> None:
        self._conn = conn
        self._rules = rules
        self.busy: list[int] = []

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.startswith("PRAGMA busy_timeout ="):
            self.busy.append(int(sql.split("=")[1]))
        rule = self._rules.get(sql)
        if isinstance(rule, BaseException):
            raise rule
        if rule is not None:
            return _Result((rule,))
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


def _busy_error() -> sqlite3.OperationalError:
    exc = sqlite3.OperationalError("database is locked")
    exc.sqlite_errorcode = 5  # type: ignore[attr-defined]
    return exc


def test_the_busy_wait_per_attempt_never_exceeds_the_time_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(store, "_monotonic", clock.monotonic)
    monkeypatch.setattr(store, "_sleep", clock.sleep)
    conn = sqlite3.connect(tmp_path / "x.db", isolation_level=None)
    proxy = ConnProxy(conn, {"PRAGMA application_id": _busy_error()})
    try:
        with pytest.raises(sqlite3.OperationalError):
            store._prepare_retrying(proxy, tmp_path, 5000)  # type: ignore[arg-type]
    finally:
        conn.close()
    waits = proxy.busy
    assert len(waits) > 3  # the busy error persisted over many attempts
    assert 4900 <= waits[0] <= 5000  # the first attempt may wait the whole budget
    # strictly less time is left each attempt, down to the 5 ms floor
    assert all(a > b or b == 5 for a, b in zip(waits, waits[1:], strict=False))
    assert waits[-1] <= 20  # the last attempt waits only what is left
    assert clock.now - 1000.0 <= 5.0 + 0.1  # the whole wait stays inside the budget


def test_a_probe_that_raises_a_non_database_sqlite_error_is_re_raised(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "x.db", isolation_level=None)
    proxy = ConnProxy(conn, {"PRAGMA application_id": sqlite3.ProgrammingError("bug")})
    try:
        with pytest.raises(sqlite3.ProgrammingError):
            store._classify(proxy, tmp_path)  # type: ignore[arg-type]
    finally:
        conn.close()


def test_a_journal_mode_that_stays_put_is_unavailable_not_contended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(store, "_monotonic", clock.monotonic)
    monkeypatch.setattr(store, "_sleep", clock.sleep)
    conn = sqlite3.connect(tmp_path / "x.db", isolation_level=None)
    proxy = ConnProxy(
        conn, {"PRAGMA journal_mode": "delete", "PRAGMA journal_mode = WAL": "delete"}
    )
    try:
        with pytest.raises(TqError) as e:
            store._enable_wal(proxy, clock.now + 1.0)  # type: ignore[arg-type]
    finally:
        conn.close()
    assert (e.value.code, e.value.reason, e.value.exit_code) == ("unavailable", None, 12)
    assert "contended" not in e.value.message and "busy" not in e.value.message


# --- the v1 schema is pinned ----------------------------------------------------------------------

V1_SCHEMA: dict[str, dict[str, object]] = {
    "accounts": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("account_id", "TEXT", 1, None, 2),
            ("display_name", "TEXT", 0, None, 0),
            ("fetched_at", "TEXT", 1, None, 0),
        ],
        "indexes": {
            "sqlite_autoindex_accounts_1": ((1, "pk", 0), [(0, "site"), (1, "account_id")])
        },
        "foreign_keys": [],
    },
    "aliases": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("alias_key", "TEXT", 1, None, 2),
            ("key", "TEXT", 1, None, 0),
        ],
        "indexes": {
            "aliases_key": ((0, "c", 0), [(0, "site"), (2, "key")]),
            "sqlite_autoindex_aliases_1": ((1, "pk", 0), [(0, "site"), (1, "alias_key")]),
        },
        "foreign_keys": [],
    },
    "board_members": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("key", "TEXT", 1, None, 2),
            ("board", "TEXT", 1, None, 3),
            ("first_seen", "TEXT", 1, None, 0),
            ("last_seen", "TEXT", 1, None, 0),
        ],
        "indexes": {
            "board_members_board": ((0, "c", 0), [(2, "board")]),
            "sqlite_autoindex_board_members_1": (
                (1, "pk", 0),
                [(0, "site"), (1, "key"), (2, "board")],
            ),
        },
        "foreign_keys": [],
    },
    "boards": {
        "columns": [
            ("name", "TEXT", 0, None, 1),
            ("source_hash", "TEXT", 0, None, 0),
            ("last_refresh_at", "TEXT", 0, None, 0),
            ("last_full_at", "TEXT", 0, None, 0),
            ("last_notified_at", "TEXT", 0, None, 0),
            ("watermark", "TEXT", 0, None, 0),
            ("status", "TEXT", 0, None, 0),
            ("status_since", "TEXT", 0, None, 0),
            ("error_json", "TEXT", 0, None, 0),
            ("retry_after", "TEXT", 0, None, 0),
            ("truncated", "INTEGER", 1, "0", 0),
        ],
        "indexes": {"sqlite_autoindex_boards_1": ((1, "pk", 0), [(0, "name")])},
        "foreign_keys": [],
    },
    "claims": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("key", "TEXT", 1, None, 2),
            ("claimed_key", "TEXT", 0, None, 0),
            ("holder", "TEXT", 0, None, 0),
            ("labels_json", "TEXT", 1, "'[]'", 0),
            ("claimed_at", "TEXT", 1, None, 0),
            ("renewed_at", "TEXT", 1, None, 0),
            ("expires_at", "TEXT", 1, None, 0),
            ("ttl_s", "INTEGER", 1, None, 0),
            ("last_state", "TEXT", 0, None, 0),
        ],
        "indexes": {"sqlite_autoindex_claims_1": ((1, "pk", 0), [(0, "site"), (1, "key")])},
        "foreign_keys": [],
    },
    "events": {
        "columns": [
            ("event_id", "TEXT", 1, None, 1),
            ("seq", "INTEGER", 1, None, 0),
            ("hook", "TEXT", 1, None, 0),
            ("entry_cmd_sha256", "TEXT", 1, None, 2),
            ("payload_json", "TEXT", 1, None, 0),
            ("created_at", "TEXT", 1, None, 0),
            ("attempts", "INTEGER", 1, "0", 0),
            ("next_attempt_at", "TEXT", 0, None, 0),
            ("lease_until", "TEXT", 0, None, 0),
            ("delivered_at", "TEXT", 0, None, 0),
        ],
        "indexes": {
            "events_undelivered": ((0, "c", 1), [(1, "seq")]),
            "events_seq": ((0, "c", 0), [(1, "seq")]),
            "sqlite_autoindex_events_1": ((1, "pk", 0), [(0, "event_id"), (3, "entry_cmd_sha256")]),
        },
        "foreign_keys": [],
    },
    "leases": {
        "columns": [
            ("object", "TEXT", 0, None, 1),
            ("holder_pid", "INTEGER", 1, None, 0),
            ("holder_start", "TEXT", 1, None, 0),
            ("expires_at", "TEXT", 1, None, 0),
        ],
        "indexes": {"sqlite_autoindex_leases_1": ((1, "pk", 0), [(0, "object")])},
        "foreign_keys": [],
    },
    "meta": {
        "columns": [("key", "TEXT", 0, None, 1), ("value", "TEXT", 1, None, 0)],
        "indexes": {"sqlite_autoindex_meta_1": ((1, "pk", 0), [(0, "key")])},
        "foreign_keys": [],
    },
    "pins": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("key", "TEXT", 1, None, 2),
            ("pin_position", "INTEGER", 1, None, 0),
            ("created_at", "TEXT", 1, None, 0),
            ("expires_at", "TEXT", 0, None, 0),
        ],
        "indexes": {"sqlite_autoindex_pins_1": ((1, "pk", 0), [(0, "site"), (1, "key")])},
        "foreign_keys": [],
    },
    "rerank_results": {
        "columns": [
            ("board", "TEXT", 1, None, 1),
            ("input_hash", "TEXT", 1, None, 2),
            ("run_id", "TEXT", 0, None, 0),
            ("result_json", "TEXT", 1, None, 0),
            ("validated_at", "TEXT", 0, None, 0),
            ("sandbox_active", "INTEGER", 0, None, 0),
            ("duration_ms", "INTEGER", 0, None, 0),
            ("cost_usd", "REAL", 0, None, 0),
            ("expires_at", "TEXT", 0, None, 0),
        ],
        "indexes": {
            "sqlite_autoindex_rerank_results_1": ((1, "pk", 0), [(0, "board"), (1, "input_hash")])
        },
        "foreign_keys": [],
    },
    "rerank_runs": {
        "columns": [("day", "TEXT", 0, None, 1), ("started", "INTEGER", 1, "0", 0)],
        "indexes": {"sqlite_autoindex_rerank_runs_1": ((1, "pk", 0), [(0, "day")])},
        "foreign_keys": [],
    },
    "skips": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("key", "TEXT", 1, None, 2),
            ("source", "TEXT", 1, None, 0),
            ("reason", "TEXT", 0, None, 0),
            ("until", "TEXT", 0, None, 0),
            ("created_at", "TEXT", 1, None, 0),
            ("actor", "TEXT", 0, None, 0),
        ],
        "indexes": {"sqlite_autoindex_skips_1": ((1, "pk", 0), [(0, "site"), (1, "key")])},
        "foreign_keys": [],
    },
    "ticket_state": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("key", "TEXT", 1, None, 2),
            ("consecutive_failures", "INTEGER", 1, "0", 0),
            ("last_failure_at", "TEXT", 0, None, 0),
        ],
        "indexes": {"sqlite_autoindex_ticket_state_1": ((1, "pk", 0), [(0, "site"), (1, "key")])},
        "foreign_keys": [],
    },
    "tickets": {
        "columns": [
            ("site", "TEXT", 1, None, 1),
            ("key", "TEXT", 1, None, 2),
            ("ticket_json", "TEXT", 1, None, 0),
            ("description", "TEXT", 0, None, 0),
            ("description_read_at", "TEXT", 0, None, 0),
            ("degraded", "INTEGER", 1, "0", 0),
            ("read_at", "TEXT", 1, None, 0),
            ("gone_at", "TEXT", 0, None, 0),
            ("hidden_at", "TEXT", 0, None, 0),
            ("state_since", "TEXT", 0, None, 0),
            ("first_seen", "TEXT", 1, None, 0),
            ("last_seen", "TEXT", 1, None, 0),
            ("updated_remote", "TEXT", 0, None, 0),
        ],
        "indexes": {"sqlite_autoindex_tickets_1": ((1, "pk", 0), [(0, "site"), (1, "key")])},
        "foreign_keys": [],
    },
}


def schema_snapshot(path: Path) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    with sqlite3.connect(path) as db:
        names = [
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
        ]
        for name in names:
            columns = [tuple(r[1:]) for r in db.execute(f'PRAGMA table_info("{name}")')]
            indexes = {}
            for row in db.execute(f'PRAGMA index_list("{name}")'):
                cols = [tuple(c[1:3]) for c in db.execute(f'PRAGMA index_info("{row[1]}")')]
                indexes[row[1]] = (tuple(row[2:]), cols)
            fks = [tuple(r[1:]) for r in db.execute(f'PRAGMA foreign_key_list("{name}")')]
            out[name] = {"columns": columns, "indexes": indexes, "foreign_keys": fks}
        objects = [
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('view', 'trigger') ORDER BY name"
            )
        ]
    assert objects == []
    return out


def test_the_v1_schema_is_pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = state(tmp_path)
    monkeypatch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:1])
    monkeypatch.setattr(store, "SCHEMA_VERSION", 1)
    with Store.open(d, now=NOW):
        pass
    assert schema_snapshot(d / "state.db") == V1_SCHEMA


# --- the outbox key -------------------------------------------------------------------------------


def test_several_entries_of_one_event_share_event_id_and_seq(tmp_path: Path) -> None:
    with Store.open(state(tmp_path), now=NOW) as s, s.write() as tx:
        seq = tx.next_seq()
        for sha in ("a" * 64, "b" * 64):
            tx.conn.execute(
                "INSERT INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, "
                "created_at) VALUES ('e1', ?, 'post-pin', ?, '{}', 't')",
                (seq, sha),
            )
        assert tx.conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2
        with pytest.raises(sqlite3.IntegrityError):  # the same entry of the same event twice
            tx.conn.execute(
                "INSERT INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, "
                "created_at) VALUES ('e1', ?, 'post-pin', ?, '{}', 't')",
                (seq, "a" * 64),
            )
