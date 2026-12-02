"""The TUI's read of the store (issue #39): the same data as ``list``, one snapshot per read."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from tests.manualhelpers import config_file, run, seed
from tests.readhelpers import (
    add_claim,
    add_pin,
    add_skip,
    mark_refreshed,
    seed_ok,
    set_account,
    sql,
)
from tests.test_hidden_side_channel import HIDDEN_CONFIG, tombstone
from tests.tuihelpers import HOSTILE_TITLES, make_ctx
from ticket_queue import statedir
from ticket_queue.exitcodes import TqError
from ticket_queue.tui import columns, snapshot
from ticket_queue.tui.snapshot import Request


def list_keys(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> list[str]:
    code, out, _ = run(capsys, cfg, "list", "--json", "--limit", "1000", *argv)
    assert code == 0
    return [t["key"] for t in json.loads(out)["tickets"]]


def test_a_missing_store_is_an_empty_snapshot_and_creates_nothing(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    snap = snapshot.load(ctx, Request())
    assert snap.rows == [] and snap.store_missing and snap.matched == 0
    assert [b.name for b in snap.boards] == ["zeta", "mid"]  # alpha is excluded
    assert all(b.refreshed_at is None and b.stale for b in snap.boards)
    assert not statedir.state_directory().exists()


def test_an_empty_store_is_an_empty_snapshot(tmp_path: Path) -> None:
    sql("SELECT 1")  # creates the store
    snap = snapshot.load(make_ctx(tmp_path), Request())
    assert snap.rows == [] and not snap.store_missing


def test_rows_are_the_tickets_list_prints_in_the_same_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("AB-1", "AB-2", "AB-3", "AB-4"):
        seed_ok(k)
    seed_ok("AB-5", board="mid")
    add_claim("AB-2")
    add_skip("AB-3")
    add_pin("AB-4", 1)
    ctx = make_ctx(tmp_path)
    cfg = config_file(tmp_path)
    for req, argv in (
        (Request(), ()),
        (Request(show_all=True), ("--all",)),
        (Request(board="mid"), ("--board", "mid")),
        (Request(query="ORDER BY key DESC"), ("--query", "ORDER BY key DESC")),
        (Request(query="claimed", show_all=True), ("--all", "--query", "claimed")),
    ):
        snap = snapshot.load(ctx, req)
        assert [r.key for r in snap.rows] == list_keys(capsys, cfg, *argv), req
        assert snap.matched == len(snap.rows)


def test_flags_and_positions_agree_with_the_store(tmp_path: Path) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    seed_ok("AB-3")
    add_claim("AB-2", holder="agent-1")
    add_skip("AB-3")
    add_pin("AB-1", 1)
    snap = snapshot.load(make_ctx(tmp_path), Request(show_all=True))
    by = {r.key: r for r in snap.rows}
    assert by["AB-1"].flags == "P" and by["AB-1"].position == 1
    assert by["AB-2"].flags == "C:agent-1"
    assert by["AB-3"].flags == "S" and by["AB-3"].position is None
    assert by["AB-3"].reasons  # why it is excluded


def test_unknown_counts_come_from_three_valued_evaluation(tmp_path: Path) -> None:
    seed_ok("AB-1", priority={"name": "High", "rank": 1})
    seed_ok("AB-2", incomplete=["priority"])
    seed_ok("AB-3", priority={"name": "Low", "rank": 4})
    snap = snapshot.load(make_ctx(tmp_path), Request(query="priority = 'high'"))
    assert [r.key for r in snap.rows] == ["AB-1"]
    assert (snap.unknown, snap.universe) == (1, 3)
    pv = snapshot.preview(snap, Request(query="priority = 'low'"))
    assert (pv.matched, pv.unknown, pv.universe) == (1, 1, 3)


def test_a_bad_query_raises_before_anything_is_read(tmp_path: Path) -> None:
    seed_ok("AB-1")
    with pytest.raises(TqError) as exc:
        snapshot.load(make_ctx(tmp_path), Request(query="status ="))
    assert exc.value.reason == "bad_query"
    with pytest.raises(TqError):
        snapshot.preview(snapshot.load(make_ctx(tmp_path), Request()), Request(query="x y"))


def test_the_quick_filter_narrows_by_title_key_or_label(tmp_path: Path) -> None:
    seed_ok("AB-1", title="Fix the login page")
    seed_ok("AB-2", title="Other", labels=["urgent"])
    seed_ok("AB-3", title="100%_sure")
    ctx = make_ctx(tmp_path)
    assert [r.key for r in snapshot.load(ctx, Request(quick="LOGIN")).rows] == ["AB-1"]
    assert [r.key for r in snapshot.load(ctx, Request(quick="urgent")).rows] == ["AB-2"]
    assert [r.key for r in snapshot.load(ctx, Request(quick="ab-3")).rows] == ["AB-3"]
    assert [r.key for r in snapshot.load(ctx, Request(quick="%_")).rows] == ["AB-3"]
    assert [r.key for r in snapshot.load(ctx, Request(quick="' OR claimed OR '")).rows] == []


def test_a_board_that_failed_marks_its_rows_stale_with_the_code(tmp_path: Path) -> None:
    seed_ok("AB-1")
    mark_refreshed("zeta")
    sql(
        "UPDATE boards SET status = 'refresh_failed', error_json = ? WHERE name = 'zeta'",
        json.dumps(
            {
                "code": "lower_failed",
                "message": "m",
                "reason": None,
                "details": {"lower_error": {"code": "auth_required"}},
            }
        ),
    )
    snap = snapshot.load(make_ctx(tmp_path), Request())
    assert [b.code for b in snap.boards] == ["auth_required", None]
    assert snap.rows[0].stale_code == "auth_required"
    assert columns.note_text(snap.rows[0], changed=False) == "[stale: auth_required]"


def test_hostile_ticket_text_survives_into_rows_unchanged_for_the_cell_cutter(
    tmp_path: Path,
) -> None:
    for i, title in enumerate(HOSTILE_TITLES):
        seed_ok(f"AB-{i + 1}", title=title)
    snap = snapshot.load(make_ctx(tmp_path), Request(show_all=True))
    assert len(snap.rows) == len(HOSTILE_TITLES)
    cols = columns.natural_widths(snap.rows, 0)
    assert all(w <= 60 for c, w in cols.items() if c == "title")


def test_a_hidden_ticket_changes_nothing_a_snapshot_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def build(world: Path, with_hidden: bool) -> list[object]:
        monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
        set_account("acct-me")
        for k in ("AB-1", "AB-2", "AB-3"):
            seed_ok(k)
        add_claim("AB-2")
        if with_hidden:
            seed_ok("SECRET-3")
            tombstone("SECRET-9")
            add_pin("SECRET-3", 1)
            add_pin("AB-3", 2)
        else:
            add_pin("AB-3", 1)
        ctx = make_ctx(world, config=HIDDEN_CONFIG)
        out: list[object] = []
        for req in (Request(), Request(show_all=True), Request(query="pinned", show_all=True)):
            snap = snapshot.load(ctx, req)
            out.append(
                (
                    [(r.ref, r.position, r.flags, r.values["score"]) for r in snap.rows],
                    snap.matched,
                    snap.universe,
                    snap.unknown,
                    [(b.name, b.status) for b in snap.boards],
                    snapshot.preview(snap, Request(query="pinned", show_all=True)),
                )
            )
        return out

    plain = tmp_path / "plain"
    hidden = tmp_path / "hidden"
    plain.mkdir()
    hidden.mkdir()
    assert build(plain, False) == build(hidden, True)


def test_a_snapshot_is_one_read_a_later_commit_does_not_change_it(tmp_path: Path) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    first = snapshot.load(ctx, Request())
    seed_ok("AB-2")
    assert [r.key for r in first.rows] == ["AB-1"]
    assert snapshot.preview(first, Request()).matched == 1  # the pool it holds, not the store
    assert [r.key for r in snapshot.load(ctx, Request()).rows] == ["AB-2", "AB-1"] or {
        r.key for r in snapshot.load(ctx, Request()).rows
    } == {"AB-1", "AB-2"}


def test_a_read_writes_nothing_to_the_store(tmp_path: Path) -> None:
    from tests.manualhelpers import dump

    seed_ok("AB-1")
    add_claim("AB-1", ttl=timedelta(seconds=-30))  # a lapsed claim is simply not live
    before = dump()
    snapshot.load(make_ctx(tmp_path), Request(show_all=True))
    assert dump() == before


def test_a_thousand_tickets_load_and_sort_by_every_column(tmp_path: Path) -> None:
    for i in range(1, 1201):
        seed(f"AB-{i}", title=f"t{i % 7}", sprints=[])
    snap = snapshot.load(make_ctx(tmp_path), Request(show_all=True))
    assert len(snap.rows) == 1200
    from ticket_queue.tui.rows import sort_rows

    for col in columns.SORTABLE:
        for desc in (False, True):
            assert len(sort_rows(snap.rows, col, desc=desc)) == 1200
