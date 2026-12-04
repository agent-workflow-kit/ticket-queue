"""A stored text value that is not valid UTF-8 never crashes a command (issue #123, D-35).

Issue #120 covered the ``tickets`` table. This audit damages every TEXT column of every table, one
column at a time (every row of the table), in a world where each table holds rows, and runs the
read, write, refresh, prune and TUI paths over it. No supported writer produces such a value (the
store layer binds Python strings), so the tests inject it straight into the store.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.claimhelpers import good, live
from tests.cmdhelpers import run, write_config
from tests.fakes import FakeBins, ticket
from tests.manualhelpers import sql
from tests.readhelpers import add_claim, add_pin, add_skip, mark_refreshed, seed_ok, set_account
from tests.test_junk_rows import ACCOUNT, READ_COMMANDS, REFRESH_CONFIG, build
from tests.tuihelpers import make_ctx
from ticket_queue.exitcodes import TqError
from ticket_queue.store import Store
from ticket_queue.tui import detail, snapshot
from ticket_queue.tui.snapshot import Request

STAMP = "2036-12-01T00:00:00Z"


def _columns() -> list[tuple[str, str]]:
    """Every ``(table, column)`` with TEXT affinity in a fresh store (read from the schema)."""
    with tempfile.TemporaryDirectory() as tmp:
        with Store.open(Path(tmp) / "s") as store, store.read() as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            out = [
                (t, c[1])
                for t in tables
                for c in conn.execute(f'PRAGMA table_info("{t}")').fetchall()
                if c[2].upper() == "TEXT"
            ]
    return out


COLUMNS = _columns()


def populate(board: str = "zeta", key: str = "AB-1") -> None:
    """One row in each table the build helper leaves empty (aliases, state, rerank, events)."""
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-0', ?)", key)
    sql(
        "INSERT INTO ticket_state(site, key, consecutive_failures, last_failure_at) "
        "VALUES ('main', ?, 2, ?)",
        key,
        STAMP,
    )
    sql(
        "INSERT INTO rerank_results(board, input_hash, run_id, result_json, expires_at) "
        "VALUES (?, 'h1', 'run1', ?, '2099-01-01T00:00:00Z')",
        board,
        json.dumps({"ranking": [{"key": key}], "excluded": []}),
    )
    sql("INSERT INTO rerank_runs(day, started) VALUES ('2036-12-01', 1)")
    sql(
        "INSERT INTO leases(object, holder_pid, holder_start, expires_at, token) "
        "VALUES ('refresh:main', 2147483646, 'gone:1', ?, 'tok')",
        STAMP,
    )
    sql(
        "INSERT INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, created_at) "
        "VALUES ('e1e1e1e1', 1, 'post-claim', ?, '{}', ?)",
        "0" * 64,
        STAMP,
    )


def damage(table: str, column: str) -> int:
    """Make ``column`` of every row of ``table`` invalid UTF-8 (unique per row); rows changed."""
    Store.open().close()
    db = sqlite3.connect(_db_path(), isolation_level=None)
    try:
        cur = db.execute(
            f'UPDATE "{table}" SET "{column}" = CAST(x\'ff\' || CAST(rowid AS BLOB) AS TEXT)'
        )
        return cur.rowcount
    finally:
        db.close()


def _db_path() -> Path:
    from ticket_queue import statedir

    return statedir.state_directory() / "state.db"


# the identifying columns whose damaged rows `prune` deletes (by rowid, D-35)
IDENT_TABLES: dict[str, tuple[str, ...]] = {
    "claims": ("site", "key"),
    "pins": ("site", "key"),
    "skips": ("site", "key"),
    "ticket_state": ("site", "key"),
    "rerank_results": ("board", "input_hash"),
    "events": ("event_id", "hook", "entry_cmd_sha256"),
}

WRITE_COMMANDS: list[tuple[str, ...]] = [
    ("rerank", "--dry-run"),
    ("prune", "--dry-run"),
    ("prune",),
    ("pin", "AB-1"),
    ("unpin", "AB-1"),
    ("skip", "AB-1"),
    ("unskip", "AB-1"),
    ("release", "AB-2"),
    ("claim", "AB-1", "--holder", "h1"),
]


def _no_internal(argv: tuple[str, ...], code: int, out: str, err: str) -> None:
    assert "internal" not in out + err, (argv, code, (out + err)[:400])


@pytest.mark.parametrize(("table", "column"), COLUMNS, ids=[f"{t}.{c}" for t, c in COLUMNS])
def test_no_command_crashes_on_a_damaged_text_column(
    table: str,
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, "{}", attach=("claim", "pin", "skip"))
    populate()
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"), account=ACCOUNT)
    assert damage(table, column) > 0
    for argv in [*READ_COMMANDS, ("show", "ZZ-9"), ("why", "ZZ-9"), ("next", "--claim")]:
        code, out, err = run(capsys, cfg, *argv, "--json")
        _no_internal(argv, code, out, err)
    for argv in WRITE_COMMANDS:
        code, out, err = run(capsys, cfg, *argv, "--json")
        _no_internal(argv, code, out, err)
    if table in IDENT_TABLES and column in IDENT_TABLES[table]:
        code, out, err = run(capsys, cfg, "prune", "--json")  # expired or damaged rows are gone
        assert code == 0, (out, err)
        test = f"instr(CAST({column} AS BLOB), x'ff') > 0"
        assert sql(f"SELECT count(*) FROM {table} WHERE {test}") == [(0,)]  # noqa: S608
    ctx = make_ctx(tmp_path)
    try:
        snap = snapshot.load(ctx, Request(show_all=True))
        for row in snap.rows:
            detail.load(ctx, f"{row.site}:{row.key}")
    except TqError as err:
        # the one documented outcome: a store without its counter row is an unreadable store
        assert (table, column) == ("meta", "key") and err.code == "unavailable", err


@pytest.mark.parametrize(("table", "column"), COLUMNS, ids=[f"{t}.{c}" for t, c in COLUMNS])
def test_refresh_survives_a_damaged_text_column(
    table: str,
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    set_account("acct-me")
    for key in ("APP-1", "APP-2", "APP-3", "APP-4"):
        seed_ok(key, board="main")
    add_claim("APP-2")
    add_pin("APP-1", 1)
    add_skip("APP-3")
    mark_refreshed("main")
    populate("main", "APP-1")
    cfg = write_config(tmp_path, REFRESH_CONFIG)
    # APP-4 left the pool: the refresh removes its member row
    tickets = [ticket("APP-1"), ticket("APP-2"), ticket("APP-3"), ticket("APP-5")]
    fakebin.scenario("ticketctl", tickets=tickets, account=ACCOUNT)
    damage(table, column)
    for argv in (("refresh", "--dry-run"), ("refresh",), ("refresh", "--full"), ("list", "--all")):
        code, out, err = run(capsys, cfg, *argv, "--json")
        _no_internal(argv, code, out, err)
