"""The per-board counts of ``boards`` (and ``refresh``): the same evaluation as ``list`` (#23)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.manualhelpers import CONFIG, config_file, ok, sql
from tests.readhelpers import add_claim, add_pin, add_skip, mark_refreshed, seed_ok

COUNTS = ("eligible", "claimed", "pinned", "pinned_blocked", "skipped")


def board(body: dict[str, Any], name: str) -> dict[str, Any]:
    return next(b for b in body["boards"] if b["board"] == name)


def test_counts_follow_the_candidate_evaluation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("AB-1", "AB-2", "AB-3", "AB-4", "AB-5", "AB-6"):
        seed_ok(k)
    seed_ok("AB-7", status={"name": "Done", "category": "done"})
    seed_ok("AB-8", board="mid")
    add_claim("AB-2")
    add_skip("AB-3")
    add_pin("AB-4", 1)
    add_pin("AB-7", 2)  # pinned and done: blocked
    add_pin("AB-5", 3, expires=timedelta(seconds=-1))  # expired: not a pin
    add_skip("AB-6", until=timedelta(seconds=-1))  # lapsed: not a skip
    mark_refreshed("zeta")
    body = ok(capsys, config_file(tmp_path), "boards", schema="boards")
    zeta = board(body, "zeta")
    assert {n: zeta[n] for n in COUNTS} == {
        "eligible": 4,  # AB-1, AB-4 (pinned), AB-5, AB-6
        "claimed": 1,
        "pinned": 1,
        "pinned_blocked": 1,
        "skipped": 1,
    }
    assert zeta["pool"] == 7
    assert board(body, "mid")["eligible"] == 1


def test_boards_and_list_agree(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed_ok(k)
    seed_ok("AB-4", board="mid")
    add_claim("AB-1")
    add_pin("AB-3", 1)
    cfg = config_file(tmp_path)
    boards = ok(capsys, cfg, "boards", schema="boards")
    for name in ("zeta", "mid"):
        listed = ok(capsys, cfg, "list", "--board", name, schema="list")
        assert board(boards, name)["eligible"] == listed["total"]
        assert board(listed, name) == board(boards, name)
        claimed = ok(capsys, cfg, "list", "--board", name, "--claimed", schema="list")
        assert board(boards, name)["claimed"] == claimed["total"]


def test_a_hidden_ticket_is_in_no_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    seed_ok("SECRET-1")
    add_claim("SECRET-1")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    zeta = board(ok(capsys, cfg, "boards", schema="boards"), "zeta")
    assert (zeta["eligible"], zeta["claimed"]) == (1, 0)


def test_a_ticket_in_two_pools_counts_for_its_owner_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-1", board="mid")
    body = ok(capsys, config_file(tmp_path), "boards", schema="boards")
    assert (board(body, "zeta")["eligible"], board(body, "mid")["eligible"]) == (1, 0)


def test_an_excluded_board_and_a_missing_store_have_no_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    fresh = ok(capsys, cfg, "boards", schema="boards")
    assert not any(n in b for b in fresh["boards"] for n in COUNTS)  # no store: nothing counted
    seed_ok("AB-1")
    body = ok(capsys, cfg, "boards", schema="boards")
    assert not any(n in board(body, "alpha") for n in COUNTS)
    assert board(body, "zeta")["eligible"] == 1


def test_counts_do_not_change_what_boards_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.manualhelpers import dump

    seed_ok("AB-1")
    add_pin("AB-1", 1, expires=timedelta(seconds=-1))
    before = dump()
    ok(capsys, config_file(tmp_path), "boards", schema="boards")
    assert dump() == before
    assert sql("SELECT COUNT(*) FROM pins") == [(1,)]
