"""The one-pass probe in front of ``model.damaged_rowids`` is equivalent to the per-row scan (D-35).

``damaged_rowids`` first asks SQLite, in C, whether any row of a table can hold damaged text; only
then does it test every row in Python. The probe may say "maybe" for a clean table (never the
reverse), so these tests compare it with the per-row definition over mixed data, and check that the
per-row path is not entered for a store of valid text.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ticket_queue import model, sweep
from ticket_queue.store import Store

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)

VALUES: list[bytes | None] = [
    b"",
    b"AB-1",
    "café".encode(),
    "€\U0001f600".encode(),
    b"a\x00b",  # valid text with a NUL inside
    b"\x00",  # a leading NUL: the per-row definition calls it damaged
    b"\x00abc",
    b"a\x00\xff",  # invalid byte after a NUL
    b"\xff",
    b"\xffabc",
    b"abc\xff",
    b"\x80",  # lone continuation byte
    b"ab\x80",
    b"\xc3",  # truncated two-byte sequence at the edge
    b"abc\xe2\x82",  # truncated three-byte sequence at the edge
    b"\xf0\x9f\x98",  # truncated four-byte sequence
    b"\xc0\xaf",  # overlong
    b"\xed\xa0\x80",  # surrogate
    None,
]


def make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.text_factory = model.tolerant_text
    conn.execute("CREATE TABLE t (a, b)")  # untyped: TEXT, BLOB, INTEGER and NULL all fit
    return conn


def insert(conn: sqlite3.Connection, a: bytes | int | None, b: bytes | int | None) -> None:
    def sql(v: bytes | int | None) -> str:
        if v is None:
            return "NULL"
        if isinstance(v, int):
            return str(v)
        return f"CAST(x'{v.hex()}' AS TEXT)" if v else "''"

    conn.execute(f"INSERT INTO t VALUES ({sql(a)}, {sql(b)})")  # noqa: S608


def per_row(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute("SELECT rowid, a, b FROM t").fetchall()
    return [r[0] for r in rows if model.is_undecodable(*r[1:])]


@pytest.mark.parametrize("seed", range(40))
def test_probe_is_positive_iff_a_row_is_damaged_and_the_damaged_rows_are_found(seed: int) -> None:
    rng = random.Random(seed)
    conn = make_conn()
    clean = [v for v in VALUES if v is not None and model.tolerant_text(v)[:1] != "\x00"]
    for _ in range(rng.randrange(0, 40)):
        pool = VALUES if rng.random() < 0.3 else clean + [None]
        insert(conn, rng.choice(pool), rng.choice(pool))
    expected = per_row(conn)
    assert model._may_be_damaged(conn, "t", ("a", "b")) == bool(expected)
    assert model.damaged_rowids(conn, "t", ("a", "b")) == expected


@pytest.mark.parametrize("value", [v for v in VALUES if v is not None])
def test_each_value_alone_and_among_many_valid_rows(value: bytes) -> None:
    conn = make_conn()
    for i in range(300):
        insert(conn, f"ok-{i}".encode(), "ü".encode())
    insert(conn, value, b"x")
    for i in range(300):
        insert(conn, b"fine", f"k{i}".encode())
    expected = per_row(conn)
    assert model.damaged_rowids(conn, "t", ("a", "b")) == expected
    assert model._may_be_damaged(conn, "t", ("a", "b")) == bool(expected)
    insert_second_col = make_conn()
    insert(insert_second_col, b"x", value)
    assert model.damaged_rowids(insert_second_col, "t", ("a", "b")) == per_row(insert_second_col)


def test_blob_and_integer_values_are_never_damaged() -> None:
    conn = make_conn()
    conn.execute("INSERT INTO t VALUES (x'ff', 7)")
    conn.execute("INSERT INTO t VALUES (x'00', NULL)")
    assert per_row(conn) == []
    assert model.damaged_rowids(conn, "t", ("a", "b")) == []  # the probe may say "maybe" here
    conn.execute("DELETE FROM t")
    conn.execute("INSERT INTO t VALUES (7, 8.5)")
    assert model._may_be_damaged(conn, "t", ("a", "b")) is False


def test_a_value_with_the_separator_then_a_nul_is_only_maybe_damaged() -> None:
    conn = make_conn()
    insert(conn, b"a\x1f\x00b", b"x")
    assert per_row(conn) == []
    assert model._may_be_damaged(conn, "t", ("a", "b")) is True  # conservative
    assert model.damaged_rowids(conn, "t", ("a", "b")) == []


def test_the_empty_table_is_clean() -> None:
    conn = make_conn()
    assert model._may_be_damaged(conn, "t", ("a", "b")) is False


def test_a_result_too_big_for_sqlite_falls_back_to_the_row_scan() -> None:
    conn = make_conn()
    insert(conn, b"ok", b"ok")
    insert(conn, b"\xff", b"ok")
    insert(conn, b"ok", b"ok")
    original = conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 5)  # the joined column no longer fits
    assert model._may_be_damaged(conn, "t", ("a", "b")) is True
    # Some SQLite builds apply the lowered limit to the per-row scan too, so restore it: the
    # probe then succeeds, says "maybe" because of the damaged row, and the scan finds it.
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, original)
    assert model.damaged_rowids(conn, "t", ("a", "b")) == [2]


def test_no_per_row_test_runs_for_valid_text_and_a_damaged_row_among_many_is_purged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(tmp_path / "state", now=NOW) as store:
        with store.write() as tx:
            c = tx.conn
            for i in range(3000):
                c.execute(f"INSERT INTO ticket_state(site, key) VALUES ('main', 'AB-{i}')")
                c.execute(
                    "INSERT INTO skips VALUES ('main', ?, 'human', NULL, NULL, "
                    "'2026-11-01T00:00:00Z', NULL)",
                    (f"AB-{i}",),
                )
            c.execute(
                "INSERT INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, "
                "created_at) VALUES ('e', 1, 'h', 'a', '{}', '2026-11-01T00:00:00Z')"
            )
        calls: list[tuple[object, ...]] = []
        real = model.is_undecodable

        def spy(*values: object) -> bool:
            calls.append(values)
            return real(*values)

        monkeypatch.setattr(model, "is_undecodable", spy)
        with store.write() as tx:
            sweep.purge_damaged(tx.conn)
        assert calls == []  # the probe found nothing: no row was tested in Python

        with store.write() as tx:
            tx.conn.execute(
                "INSERT INTO skips VALUES ('main', CAST(x'41ff' AS TEXT), 'human', NULL, NULL, "
                "'2026-11-01T00:00:00Z', NULL)"
            )
            sweep.purge_damaged(tx.conn)
        assert calls  # the scan ran, and removed the damaged row only
        with store.write() as tx:
            assert tx.conn.execute("SELECT count(*) FROM skips").fetchone()[0] == 3000
            assert (
                tx.conn.execute(
                    "SELECT count(*) FROM skips WHERE instr(CAST(key AS BLOB), x'ff') > 0"
                ).fetchone()[0]
                == 0
            )
