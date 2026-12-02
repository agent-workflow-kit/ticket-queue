"""``D`` of the query panel writes the default query as a drop-in (issue #39)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from tests.cmdhelpers import write_config
from ticket_queue.config import load_config
from ticket_queue.tui import dropin


def make(tmp_path: Path, text: str = "ticketctl:\n  default_site: main\n") -> Path:
    base = tmp_path / "cfg"
    base.mkdir(mode=0o700)
    return write_config(base, text)


def test_the_drop_in_overrides_browse_query_of_config_yaml(tmp_path: Path) -> None:
    config = make(tmp_path, "browse:\n  query: blocked\n")
    cfg = load_config(config)
    assert cfg.browse.query == "blocked"
    written = dropin.write_default(cfg.dropin_dir, "mine AND NOT blocked ORDER BY score DESC")
    assert written == config.parent / "config.d" / "90-browse-query.yaml"
    assert load_config(config).browse.query == "mine AND NOT blocked ORDER BY score DESC"


def test_the_file_is_private_and_no_temporary_file_remains(tmp_path: Path) -> None:
    config = make(tmp_path)
    written = dropin.write_default(load_config(config).dropin_dir, "mine")
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert sorted(p.name for p in written.parent.iterdir()) == ["90-browse-query.yaml"]
    assert stat.S_IMODE(written.parent.stat().st_mode) == 0o700


def test_an_empty_query_clears_the_default(tmp_path: Path) -> None:
    config = make(tmp_path, "browse:\n  query: blocked\n")
    dropin.write_default(load_config(config).dropin_dir, "")
    assert load_config(config).browse.query is None


@pytest.mark.parametrize(
    "text",
    ["status =", "x" * 1001, "mine\nAND blocked", "status = '\x1b'"],
)
def test_a_query_that_would_not_load_is_refused_and_nothing_is_written(
    tmp_path: Path, text: str
) -> None:
    config = make(tmp_path)
    cfg = load_config(config)
    with pytest.raises(dropin.DropinError):
        dropin.write_default(cfg.dropin_dir, text)
    assert not (config.parent / "config.d" / "90-browse-query.yaml").exists()


def test_a_hostile_query_text_is_stored_as_a_plain_string(tmp_path: Path) -> None:
    config = make(tmp_path)
    text = "title = '!!python/object/apply:os.system [x]: #y'"
    dropin.write_default(load_config(config).dropin_dir, text)
    assert load_config(config).browse.query == text


def test_a_directory_writable_by_others_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir()
    d.chmod(0o775)
    with pytest.raises(dropin.DropinError, match="writable"):
        dropin.write_default(d, "mine")
    assert list(d.iterdir()) == []


def test_a_symlinked_config_directory_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (config.parent / "config.d").symlink_to(real)
    with pytest.raises(dropin.DropinError):
        dropin.write_default(config.parent / "config.d", "mine")
    assert list(real.iterdir()) == []


def test_no_directory_to_write_into_is_an_error() -> None:
    with pytest.raises(dropin.DropinError):
        dropin.write_default(None, "mine")


def test_stale_temporary_files_are_deleted_at_start(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    (d / ".90-browse-query.tmp").write_text("junk", encoding="utf-8")
    outside = tmp_path / "keep"
    outside.write_text("keep", encoding="utf-8")
    dropin.clean_stale(d)
    assert not (d / ".90-browse-query.tmp").exists()
    (d / ".90-browse-query.tmp").symlink_to(outside)
    dropin.clean_stale(d)
    assert not (d / ".90-browse-query.tmp").is_symlink() and outside.read_text() == "keep"
    dropin.clean_stale(tmp_path / "absent")  # nothing to clean is fine
    assert os.listdir(d) == []
