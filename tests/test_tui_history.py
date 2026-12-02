"""The query history file of the TUI (issue #39): rules of docs/interface.md, Query panel."""

from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path

from ticket_queue import statedir
from ticket_queue.tui import history


def path() -> Path:
    return statedir.state_directory() / "browse-history"


def test_there_is_no_history_before_the_first_save_and_loading_creates_nothing() -> None:
    assert history.load() == []
    assert not statedir.state_directory().exists()


def test_a_saved_query_loads_newest_first_in_a_private_file() -> None:
    assert history.remember("mine") is not None
    assert history.remember("blocked") is not None
    assert history.load() == ["blocked", "mine"]
    assert stat.S_IMODE(path().stat().st_mode) == 0o600
    assert stat.S_IMODE(statedir.state_directory().stat().st_mode) == 0o700


def test_a_repeated_query_moves_to_the_front_without_a_duplicate() -> None:
    for q in ("mine", "blocked", "mine"):
        history.remember(q)
    assert history.load() == ["mine", "blocked"]


def test_the_history_keeps_at_most_100_queries() -> None:
    for i in range(130):
        history.remember(f"estimate > {i}")
    got = history.load()
    assert len(got) == 100 and got[0] == "estimate > 129" and got[-1] == "estimate > 30"


def test_only_valid_one_line_queries_up_to_1000_characters_are_saved() -> None:
    assert history.remember("status =") is None  # invalid
    assert history.remember("") is None  # nothing to remember
    assert history.remember("mine\nAND blocked") is None  # one line per entry
    assert history.remember("status = '" + "x" * 1000 + "'") is None  # over 1000
    assert history.remember("title = '" + "x" * 250 + "'") is None  # a string over 200 characters
    assert history.load() == []
    assert history.remember("title = '" + "é" * 150 + "'") is not None  # within both limits


def test_every_line_is_validated_again_on_load() -> None:
    history.remember("mine")
    with path().open("a", encoding="utf-8") as fh:
        fh.write("status =\n\x1b[31mred\n" + "a" * 2000 + "\nblocked\n\n")
    assert set(history.load()) == {"mine", "blocked"}


def test_a_file_that_is_not_utf8_or_holds_nul_loads_the_valid_lines_only() -> None:
    history.remember("mine")
    with path().open("ab") as fh:
        fh.write(b"\xff\xfe\x00bad\nclaimed\n")
    assert "mine" in history.load() and "claimed" in history.load()


def test_a_save_merges_the_entries_another_instance_saved() -> None:
    history.remember("mine")
    mine = history.load()
    path().write_text("blocked\nmine\n", encoding="utf-8")  # another instance saved meanwhile
    path().chmod(0o600)
    merged = history.remember("claimed", known=mine)
    assert merged == ["claimed", "mine", "blocked"]
    assert history.load() == ["claimed", "mine", "blocked"]


def test_the_save_is_dropped_while_another_instance_holds_the_lock() -> None:
    history.remember("mine")
    before = path().read_text(encoding="utf-8")
    lock = os.open(
        statedir.state_directory() / "browse-history.lock", os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert history.remember("blocked") is None
    finally:
        os.close(lock)
    assert path().read_text(encoding="utf-8") == before


def test_a_symlinked_or_wide_open_history_file_is_not_read_or_replaced(tmp_path: Path) -> None:
    history.remember("mine")
    target = tmp_path / "elsewhere"
    target.write_text("secret\n", encoding="utf-8")
    path().unlink()
    path().symlink_to(target)
    assert history.load() == []
    assert history.remember("blocked") is None
    assert target.read_text(encoding="utf-8") == "secret\n"
    path().unlink()
    path().write_text("mine\n", encoding="utf-8")
    path().chmod(0o644)
    assert history.load() == []


def test_no_temporary_file_is_left_behind() -> None:
    history.remember("mine")
    history.remember("blocked")
    assert sorted(p.name for p in statedir.state_directory().iterdir()) == [
        "browse-history",
        "browse-history.lock",
    ]
