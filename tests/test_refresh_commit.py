"""Refresh commit phase: membership, watermark, rebuild, atomicity (issue #18)."""
# ruff: noqa: E501

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import leases, refresh, ticketstore
from ticket_queue.exitcodes import TqError
from ticket_queue.fetch import FetchedTicket, FetchResult
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.logs import LogFile
from ticket_queue.store import META_HIDDEN_HASH, Store, format_ts

from .fakes import ticket
from .helpers import clean_env, validate_against

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
START = NOW - timedelta(minutes=1)
OLD = NOW - timedelta(days=1)
HASH = "a" * 64
OLD_HASH = "b" * 64
NO_HIDDEN = HiddenRules()


_LEASES: dict[tuple[Path, str], leases.Lease] = {}


@pytest.fixture
def st(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "state", now=NOW) as s:
        yield s


def log_of(s: Store) -> LogFile:
    return LogFile(s.directory, 10 * 1024 * 1024, 3)


def tickets(
    *keys: str, updated: str = "2026-11-28T10:00:00Z", **over: Any
) -> tuple[FetchedTicket, ...]:
    return tuple(FetchedTicket(k, ticket(k, updated=updated, **over), START) for k in keys)


def fr(
    ts: tuple[FetchedTicket, ...] = (),
    *,
    board: str = "main",
    mode: str = "full",
    outcome: str = "complete",
    source_changed: bool = False,
    source_hash: str = HASH,
    max_updated: datetime | None = None,
    pages: int = 1,
) -> FetchResult:
    return FetchResult(
        board=board, site="main", mode=mode, mode_reason="first", source_changed=source_changed,  # type: ignore[arg-type]
        source_hash=source_hash, outcome=outcome, started_at=START, tickets=ts,  # type: ignore[arg-type]
        pages=pages, max_updated=max_updated,
    )  # fmt: skip


def commit(
    s: Store, result: FetchResult, lease: leases.Lease | None = None, **kw: Any
) -> refresh.CommitResult:
    own = lease
    if own is None and not kw.get("dry_run"):
        own = _LEASES.get((s.directory, result.board))
        if own is None:
            own = leases.try_acquire(s, "refresh", result.board, heartbeat=False)
            assert own is not None
            _LEASES[(s.directory, result.board)] = own
    kw.setdefault("hidden", NO_HIDDEN)
    return refresh.commit_board(s, result, lease=own, log=log_of(s), **kw)


def dump(s: Store) -> list[str]:
    with s.read() as conn:
        return [line for line in conn.iterdump() if "leases" not in line]


def log_records(s: Store) -> list[dict[str, Any]]:
    path = s.directory / "log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def members(s: Store, board: str = "main") -> list[str]:
    with s.read() as conn:
        return [
            r[0]
            for r in conn.execute(
                "SELECT key FROM board_members WHERE board=? ORDER BY key", (board,)
            )
        ]


def board_row(s: Store, board: str = "main") -> dict[str, Any] | None:
    with s.read() as conn:
        conn.row_factory = __import__("sqlite3").Row
        r = conn.execute("SELECT * FROM boards WHERE name=?", (board,)).fetchone()
        return None if r is None else dict(r)


def ticket_keys(s: Store) -> list[str]:
    with s.read() as conn:
        return [r[0] for r in conn.execute("SELECT key FROM tickets ORDER BY key")]


def put_rerank(s: Store, board: str, input_hash: str, keys: list[str]) -> None:
    with s.write() as tx:
        tx.conn.execute(
            "INSERT INTO rerank_results(board, input_hash, result_json) VALUES (?,?,?)",
            (board, input_hash, json.dumps({"order": [{"key": k} for k in keys]})),
        )


def rerank_boards(s: Store) -> list[tuple[str, str]]:
    with s.read() as conn:
        return [
            (r[0], r[1])
            for r in conn.execute("SELECT board, input_hash FROM rerank_results ORDER BY 1, 2")
        ]


# -- a complete full rebuild ----------------------------------------------------------------


def test_first_complete_full_rebuild_stores_everything(st: Store) -> None:
    res = commit(st, fr(tickets("APP-2", "APP-1")))
    assert res.committed and not res.dry_run
    assert ticket_keys(st) == ["APP-1", "APP-2"]
    assert members(st) == ["APP-1", "APP-2"]
    row = board_row(st)
    assert row is not None
    assert row["source_hash"] == HASH
    assert row["watermark"] == format_ts(START)
    assert row["last_full_at"] == format_ts(START)
    assert row["last_refresh_at"] == format_ts(NOW)
    assert (row["status"], row["truncated"], row["error_json"], row["retry_after"]) == (
        "ok",
        0,
        None,
        None,
    )
    assert res.counts == refresh.CommitCounts(fetched=2, upserted=2, members_removed=0)
    assert (res.status, res.mode, res.fetch, res.pages) == ("ok", "full", "complete", 1)
    assert res.refreshed_at == format_ts(NOW)
    assert res.last_full_at == format_ts(START)


def test_refresh_log_record_is_written_and_valid(st: Store) -> None:
    commit(st, fr(tickets("APP-1")), duration_ms=1234, decision_ids=["d1"])
    (rec,) = log_records(st)
    validate_against("log.json", rec)
    assert (rec["event"], rec["board"], rec["status"], rec["mode"], rec["duration_ms"]) == (
        "refresh",
        "main",
        "ok",
        "full",
        1234,
    )
    assert rec["counts"]["fetched"] == 1
    assert rec["decision_ids"] == ["d1"]


def test_full_rebuild_removes_members_not_seen_and_keeps_ticket_rows(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2", "APP-3")))
    res = commit(st, fr(tickets("APP-1")))
    assert members(st) == ["APP-1"]
    assert ticket_keys(st) == ["APP-1", "APP-2", "APP-3"]  # prune owns ticket deletion
    assert res.counts.members_removed == 2


def test_removal_is_per_board_and_a_ticket_in_two_boards_keeps_the_other_member(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2"), board="a"))
    commit(st, fr(tickets("APP-2", "APP-3"), board="b"))
    commit(st, fr(tickets("APP-1"), board="a"))
    assert members(st, "a") == ["APP-1"]
    assert members(st, "b") == ["APP-2", "APP-3"]


def test_same_ticket_in_two_boards_is_one_row_with_two_members(st: Store) -> None:
    commit(st, fr(tickets("APP-1"), board="a"))
    commit(st, fr(tickets("APP-1"), board="b"))
    assert ticket_keys(st) == ["APP-1"]
    assert members(st, "a") == members(st, "b") == ["APP-1"]


def test_member_first_seen_is_kept_and_last_seen_advances(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    later = FetchedTicket("APP-1", ticket("APP-1"), NOW)
    commit(st, fr((later,), mode="incremental"))
    with st.read() as conn:
        first, last = conn.execute("SELECT first_seen, last_seen FROM board_members").fetchone()
    assert first == format_ts(START)
    assert last == format_ts(NOW)


def test_members_of_another_site_are_removed_by_a_complete_full_rebuild(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    with st.write() as tx:
        ticketstore.upsert_member(tx, "other", "ZZ-1", "main", format_ts(OLD))
    res = commit(st, fr(tickets("APP-1")))
    assert res.counts.members_removed == 1
    with st.read() as conn:
        assert (
            conn.execute("SELECT count(*) FROM board_members WHERE site='other'").fetchone()[0] == 0
        )


# -- incremental and truncated fetches ----------------------------------------------------------


def test_complete_incremental_keeps_members_and_last_full_at(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    first = board_row(st)
    assert first is not None
    later = START + timedelta(minutes=10)
    inc = fr(tickets("APP-1"), mode="incremental")
    object.__setattr__(inc, "started_at", later)
    res = commit(st, inc)
    assert members(st) == ["APP-1", "APP-2"]
    row = board_row(st)
    assert row is not None
    assert row["last_full_at"] == format_ts(START)
    assert row["watermark"] == format_ts(later)
    assert res.counts.members_removed == 0
    assert first["last_full_at"] == row["last_full_at"]


def test_truncated_incremental_sets_watermark_to_max_updated_and_status_truncated(
    st: Store,
) -> None:
    commit(st, fr(tickets("APP-1")))
    with st.write() as tx:
        tx.conn.execute("UPDATE boards SET watermark = ?", (format_ts(START - timedelta(hours=5)),))
    maxu = START - timedelta(hours=1)
    res = commit(
        st, fr(tickets("APP-1", "APP-9"), mode="incremental", outcome="truncated", max_updated=maxu)
    )
    row = board_row(st)
    assert row is not None
    assert row["watermark"] == format_ts(maxu)
    assert (row["status"], row["truncated"]) == ("truncated", 1)
    assert row["last_full_at"] == format_ts(START)
    assert row["last_refresh_at"] == format_ts(NOW)
    assert res.status == "truncated" and res.fetch == "truncated"
    assert members(st) == ["APP-1", "APP-9"]


def test_truncated_incremental_never_moves_the_watermark_backward(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))  # watermark = START
    early = START - timedelta(days=2)
    commit(st, fr(tickets("APP-2"), mode="incremental", outcome="truncated", max_updated=early))
    row = board_row(st)
    assert row is not None
    assert row["watermark"] == format_ts(START)


def test_truncated_incremental_with_no_valid_updated_leaves_the_watermark(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    commit(st, fr(tickets("APP-2"), mode="incremental", outcome="truncated", max_updated=None))
    row = board_row(st)
    assert row is not None and row["watermark"] == format_ts(START)


def test_truncated_full_rebuild_commits_upserts_but_no_removal_and_no_bookkeeping(
    st: Store,
) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    before = board_row(st)
    assert before is not None
    res = commit(
        st,
        fr(
            tickets("APP-1", "APP-3"),
            outcome="truncated",
            source_changed=True,
            source_hash=OLD_HASH,
        ),
    )
    row = board_row(st)
    assert row is not None
    assert members(st) == ["APP-1", "APP-2", "APP-3"]
    assert row["watermark"] == before["watermark"]
    assert row["last_full_at"] == before["last_full_at"]
    assert row["source_hash"] == HASH  # not stored: the next refresh is a full rebuild again
    assert (row["status"], row["truncated"]) == ("truncated", 1)
    assert res.counts.members_removed == 0


def test_truncated_first_rebuild_leaves_hash_watermark_and_last_full_null(st: Store) -> None:
    commit(st, fr(tickets("APP-1"), outcome="truncated"))
    row = board_row(st)
    assert row is not None
    assert (row["source_hash"], row["watermark"], row["last_full_at"]) == (None, None, None)
    assert row["last_refresh_at"] == format_ts(NOW)


def test_complete_fetch_resets_a_future_stored_watermark_to_the_fetch_start(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    with st.write() as tx:
        tx.conn.execute("UPDATE boards SET watermark = ?", (format_ts(NOW + timedelta(days=3)),))
    commit(st, fr(tickets("APP-1"), mode="incremental"))
    row = board_row(st)
    assert row is not None and row["watermark"] == format_ts(START)


def test_status_since_changes_only_with_the_status_and_other_columns_are_kept(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    with st.write() as tx:
        tx.conn.execute(
            "UPDATE boards SET last_notified_at='2026-11-01T00:00:00Z', error_json='{}', retry_after='2026-12-01T00:00:00Z', status='refresh_failed', status_since='2026-11-02T00:00:00Z'"
        )
    commit(st, fr(tickets("APP-1"), mode="incremental"))
    row = board_row(st)
    assert row is not None
    assert row["status"] == "ok"
    assert row["status_since"] == format_ts(NOW)
    assert (row["error_json"], row["retry_after"]) == (None, None)
    assert row["last_notified_at"] == "2026-11-01T00:00:00Z"
    commit(st, fr(tickets("APP-1"), mode="incremental"))
    again = board_row(st)
    assert again is not None and again["status_since"] == format_ts(NOW)


# -- failed fetch -----------------------------------------------------------------------------


def test_failed_fetch_changes_nothing(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    before = dump(st)
    seq_before = len(log_records(st))
    res = commit(st, fr((), outcome="failed", mode="incremental"))
    assert not res.committed
    assert res.status is None
    assert dump(st) == before
    assert len(log_records(st)) == seq_before


def test_failed_fetch_needs_no_lease(st: Store) -> None:
    res = refresh.commit_board(
        st, fr((), outcome="failed"), lease=None, log=log_of(st), hidden=NO_HIDDEN
    )
    assert not res.committed
    assert board_row(st) is None


# -- lease, atomicity, dry run ---------------------------------------------------------------


def test_lost_lease_writes_nothing(st: Store) -> None:
    lease = leases.try_acquire(st, "refresh", "main", heartbeat=False)
    assert lease is not None
    before = dump(st)
    with st.write() as tx:
        tx.conn.execute("UPDATE leases SET token = 'x' || substr(token, 2)")
    mid = dump(st)
    with pytest.raises(TqError) as exc:
        refresh.commit_board(
            st, fr(tickets("APP-1")), lease=lease, log=log_of(st), hidden=NO_HIDDEN
        )
    assert exc.value.code == "unavailable"
    assert dump(st) == mid == before
    assert log_records(st) == []


def test_the_lease_is_checked_inside_the_write_transaction(
    st: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = leases.try_acquire(st, "refresh", "main", heartbeat=False)
    assert lease is not None
    seen: list[bool] = []
    orig = lease.assert_held

    def spy(tx: Any) -> None:
        seen.append(tx.conn.in_transaction)
        orig(tx)

    monkeypatch.setattr(lease, "assert_held", spy)
    refresh.commit_board(st, fr(tickets("APP-1")), lease=lease, log=log_of(st), hidden=NO_HIDDEN)
    assert seen == [True]


def test_a_missing_lease_is_refused_for_a_real_commit(st: Store) -> None:
    with pytest.raises(ValueError):
        refresh.commit_board(st, fr(tickets("APP-1")), lease=None, log=log_of(st), hidden=NO_HIDDEN)
    assert ticket_keys(st) == []


def test_a_failure_midway_rolls_everything_back(st: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    before = dump(st)
    logged = len(log_records(st))
    real = ticketstore.write_ticket
    calls = {"n": 0}

    def flaky(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("boom")
        return real(*a, **k)

    monkeypatch.setattr(ticketstore, "write_ticket", flaky)
    with pytest.raises(RuntimeError):
        commit(st, fr(tickets("APP-1", "APP-3", "APP-4", "APP-5")))
    assert dump(st) == before
    assert len(log_records(st)) == logged


def test_dry_run_reports_the_real_counts_and_writes_nothing(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    before = dump(st)
    logged = len(log_records(st))
    planned = commit(st, fr(tickets("APP-1", "APP-3")), dry_run=True)
    assert planned.dry_run and not planned.committed
    assert planned.counts == refresh.CommitCounts(fetched=2, upserted=2, members_removed=1)
    assert dump(st) == before
    assert len(log_records(st)) == logged
    real = commit(st, fr(tickets("APP-1", "APP-3")))
    assert real.counts == planned.counts


def test_dry_run_of_a_failed_fetch_is_not_committed(st: Store) -> None:
    res = commit(st, fr((), outcome="failed"), dry_run=True)
    assert not res.committed and res.dry_run


# -- source change, hidden change ---------------------------------------------------------------


def test_source_changed_deletes_only_this_boards_rerank_results(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    put_rerank(st, "main", "h1", ["APP-1"])
    put_rerank(st, "other", "h2", ["APP-1"])
    res = commit(st, fr(tickets("APP-1"), source_changed=True, source_hash=OLD_HASH))
    assert rerank_boards(st) == [("other", "h2")]
    assert res.source_changed and res.rerank_deleted == 1
    row = board_row(st)
    assert row is not None and row["source_hash"] == OLD_HASH


def test_rerank_results_survive_when_the_source_is_unchanged(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    put_rerank(st, "main", "h1", ["APP-1"])
    commit(st, fr(tickets("APP-1"), mode="incremental"))
    assert rerank_boards(st) == [("main", "h1")]


def test_source_changed_with_a_truncated_rebuild_still_drops_the_rerank_result(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    put_rerank(st, "main", "h1", ["APP-1"])
    commit(st, fr(tickets("APP-1"), outcome="truncated", source_changed=True, source_hash=OLD_HASH))
    assert rerank_boards(st) == []


def test_a_failed_fetch_keeps_the_rerank_result(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    put_rerank(st, "main", "h1", ["APP-1"])
    commit(st, fr((), outcome="failed", source_changed=True))
    assert rerank_boards(st) == [("main", "h1")]


def test_hidden_change_tombstones_stored_rows_and_drops_rerank_results_naming_them(
    st: Store,
) -> None:
    commit(st, fr(tickets("APP-1", "SECRET-1", "SECRET-2")))
    put_rerank(st, "main", "named", ["APP-1", "SECRET-1"])
    put_rerank(st, "main", "clean", ["APP-1"])
    hidden = HiddenRules(projects=["SECRET"])
    res = commit(st, fr(tickets("APP-1"), mode="incremental"), hidden=hidden)
    assert res.tombstoned == (("main", "SECRET-1"), ("main", "SECRET-2"))
    with st.read() as conn:
        hidden_at = dict(conn.execute("SELECT key, hidden_at IS NOT NULL FROM tickets"))
        assert hidden_at == {"APP-1": 0, "SECRET-1": 1, "SECRET-2": 1}
        assert (
            conn.execute("SELECT value FROM meta WHERE key=?", (META_HIDDEN_HASH,)).fetchone()[0]
            == hidden.digest()
        )
    assert rerank_boards(st) == [("main", "clean")]


def test_hidden_unchanged_sweeps_nothing(st: Store) -> None:
    hidden = HiddenRules(projects=["SECRET"])
    commit(st, fr(tickets("APP-1")), hidden=hidden)
    res = commit(st, fr(tickets("APP-1"), mode="incremental"), hidden=hidden)
    assert res.tombstoned == ()


def test_a_fetched_hidden_ticket_is_stored_as_a_tombstone_and_still_a_member(st: Store) -> None:
    commit(st, fr(tickets("SECRET-1", "APP-1")), hidden=HiddenRules(projects=["SECRET"]))
    with st.read() as conn:
        assert (
            conn.execute(
                "SELECT hidden_at IS NOT NULL FROM tickets WHERE key='SECRET-1'"
            ).fetchone()[0]
            == 1
        )
    assert members(st) == ["APP-1", "SECRET-1"]


# -- claims ended by the writer ---------------------------------------------------------------


def test_claims_ended_by_the_writer_are_logged_as_release_records(
    st: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ticketstore.write_ticket

    def merging(tx: Any, raw: Any, **k: Any) -> Any:
        res = real(tx, raw, **k)
        res.ended_claims.append(
            {
                "site": "main",
                "key": "OLD-1",
                "holder": "agent-1",
                "labels": [],
                "claimed_at": "2026-11-29T10:00:00Z",
                "expires_at": "2026-11-29T13:00:00Z",
                "reason": "merged",
            }
        )
        return res

    monkeypatch.setattr(ticketstore, "write_ticket", merging)
    res = commit(st, fr(tickets("APP-1")))
    recs = log_records(st)
    assert [r["event"] for r in recs] == ["release", "refresh"]
    validate_against("log.json", recs[0])
    assert (recs[0]["key"], recs[0]["reason"], recs[0]["holder"], recs[0]["failed"]) == (
        "OLD-1",
        "merged",
        "agent-1",
        False,
    )
    assert len(res.ended_claims) == 1


# -- size, determinism, processes ---------------------------------------------------------------


def test_thousands_of_tickets_commit_in_one_transaction(st: Store) -> None:
    keys = [f"APP-{i}" for i in range(1, 3001)]
    res = commit(st, fr(tickets(*keys)))
    assert res.counts.fetched == res.counts.upserted == 3000
    assert len(members(st)) == 3000
    assert len(log_records(st)) == 1


def test_result_does_not_depend_on_fetch_order(tmp_path: Path) -> None:
    dumps = []
    for i, order in enumerate((["APP-1", "APP-2", "APP-3"], ["APP-3", "APP-1", "APP-2"])):
        with Store.open(tmp_path / f"s{i}", now=NOW) as s:
            commit(s, fr(tickets(*order)))
            dumps.append([ln for ln in dump(s) if "log" not in ln])
    assert dumps[0] == dumps[1]


def test_two_processes_one_board_one_wins(st: Store, tmp_path: Path) -> None:
    lease = leases.try_acquire(st, "refresh", "main", heartbeat=False)
    assert lease is not None
    code = textwrap.dedent(
        f"""
        import sys
        from datetime import datetime, timezone
        from pathlib import Path
        from ticket_queue import leases
        from ticket_queue.store import Store
        with Store.open(Path({str(st.directory)!r}), now=datetime.now(timezone.utc)) as s:
            with leases.held(s, "refresh", "main", heartbeat=False) as lease:
                print("none" if lease is None else "held")
        """
    )
    home = tmp_path / "home"
    home.mkdir()
    out = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env=clean_env(home),
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "none"
    res = refresh.commit_board(
        st, fr(tickets("APP-1")), lease=lease, log=log_of(st), hidden=NO_HIDDEN
    )
    assert res.committed
