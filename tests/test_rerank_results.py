"""Stored re-rank results: the stored shape, hostile rows, and the commands' use of the store."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ticket_queue.rerank import results
from ticket_queue.rerank.output_doc import Entry as OutEntry
from ticket_queue.rerank.output_doc import Output
from ticket_queue.store import Store

from .cmdhelpers import run_json
from .golden import assert_golden
from .readhelpers import add_claim
from .refreshhelpers import log_records, rows
from .rerankhelpers import config, seed_three

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
H = "a" * 64


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        "{}",
        '{"ranking": "x"}',
        '{"ranking": [{"key": "A-1"}]}',
        '{"ranking": [{"key": "A-1", "reason": "r", "extra": 1}]}',
        '{"ranking": [{"key": 1, "reason": "r"}]}',
        '{"ranking": [{"key": "A-1", "reason": "r"}], "excluded": [{"key": "A-1", "reason": "r"}]}',
        '{"ranking": [{"key": "A-1", "reason": "r"}, {"key": "A-1", "reason": "r"}]}',
        None,
    ],
)
def test_a_stored_result_that_is_not_the_shape_reads_as_no_result(text: object) -> None:
    assert results.decode(text) is None


def test_save_replaces_the_boards_other_rows_and_keeps_other_boards() -> None:
    out = Output((OutEntry("A-1", "r"),), (OutEntry("A-2", "x"),), None)
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            for board, digest in (("b1", "1" * 64), ("b1", "2" * 64), ("b2", "3" * 64)):
                results.save(
                    tx, board, digest, "0" * 32, out, now=NOW, ttl=timedelta(hours=1),
                    sandbox_active=None, duration_ms=1, cost_usd=None,
                )  # fmt: skip
        with store.read() as conn:
            first = results.latest(conn, "b1")
            assert first is not None and first.input_hash == "2" * 64
            assert [e.key for e in first.ranking] == ["A-1"]
            assert [e.key for e in first.excluded] == ["A-2"]
            assert first.expires_at == NOW + timedelta(hours=1)
            assert conn.execute("SELECT count(*) FROM rerank_results").fetchone()[0] == 2
            assert results.latest(conn, "none") is None


def test_an_unreadable_newer_row_does_not_hide_an_older_good_one() -> None:
    out = Output((OutEntry("A-1", "r"),), (), None)
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            results.save(
                tx, "b", H, "0" * 32, out, now=NOW, ttl=timedelta(hours=1),
                sandbox_active=True, duration_ms=1, cost_usd=0.5,
            )  # fmt: skip
            tx.conn.execute(
                "INSERT INTO rerank_results(board, input_hash, result_json, validated_at, "
                "expires_at) VALUES ('b', ?, 'garbage', '2026-11-29T13:00:00Z', NULL)",
                ("f" * 64,),
            )
        with store.read() as conn:
            found = results.latest(conn, "b")
    assert found is not None and found.input_hash == H and found.sandbox_active is True


def test_the_rerank_command_runs_the_housekeeping_sweep_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    add_claim("AB-1", ttl=timedelta(hours=-1))  # a lapsed claim
    assert rows("SELECT count(*) FROM claims") == [(1,)]
    code, _ = run_json(capsys, cfg, "rerank")
    assert code == 0
    assert rows("SELECT count(*) FROM claims") == [(0,)]  # swept before the run read anything


def test_goals_over_their_limit_end_the_run_before_it_starts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    (tmp_path / "goals.txt").write_text("g" * 3000)
    (tmp_path / "goals.txt").chmod(0o600)
    cfg.write_text(cfg.read_text().replace("goals: ship the thing", "goals_file: goals.txt"))
    seed_three()
    code, body = run_json(capsys, cfg, "rerank")
    assert code == 12 and body["error"]["code"] == "rerank_failed"
    (res,) = [r for r in body["error"]["details"]["results"] if r["board"] == "zeta"]
    assert res["reason"] == "input_invalid" and res["run_id"] is not None
    assert rows("SELECT count(*) FROM rerank_runs") == [(0,)]  # never started: not counted
    assert [r["reason"] for r in log_records() if r["event"] == "rerank"] == ["input_invalid"]


def test_a_missing_goals_file_is_a_failed_run_not_a_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    cfg.write_text(cfg.read_text().replace("goals: ship the thing", "goals_file: nope.txt"))
    seed_three()
    code, body = run_json(capsys, cfg, "rerank")
    assert code == 12
    (res,) = [r for r in body["error"]["details"]["results"] if r["board"] == "zeta"]
    assert (res["outcome"], res["reason"]) == ("failed", "input_invalid")
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]


def test_the_text_output_matches_the_golden_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from .cmdhelpers import run

    cfg = config(tmp_path)
    seed_three()
    code, out, _ = run(capsys, cfg, "rerank")
    assert code == 0
    assert_golden("rerank.txt", out)


def test_prune_removes_the_run_state_of_a_board_that_is_gone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert run_json(capsys, cfg, "rerank")[0] == 0
    with Store.open() as store, store.write() as tx:
        results.set_state(tx, "removed", results.State(failures=2, last_outcome="failed"))
    assert rows("SELECT count(*) FROM meta WHERE key LIKE 'rerank_state:%'") == [(2,)]
    assert run_json(capsys, cfg, "prune")[0] == 0
    assert rows("SELECT key FROM meta WHERE key LIKE 'rerank_state:%'") == [("rerank_state:zeta",)]


def test_a_start_under_the_limit_counts_and_one_at_the_limit_is_refused() -> None:
    with Store.open(now=NOW) as store:
        with store.write() as tx:
            assert results.try_start_reason(tx, NOW, 2, None) is None
        with store.write() as tx:
            assert results.try_start_reason(tx, NOW, 2, None) is None
        with store.write() as tx:
            assert (
                results.try_start_reason(tx, NOW, 2, None) == "daily_limit"
            )  # the second start saw the limit
        with store.write() as tx:
            assert (
                results.try_start_reason(tx, NOW, None, None) is None
            )  # a manual start has no limit
        with store.read() as conn:
            assert results.started_today(conn, NOW) == 3
