"""The writer of ``config.d/50-views.yaml`` (issue #45)."""

from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path

import pytest

from tests.cmdhelpers import write_config
from ticket_queue.config import load_config
from ticket_queue.tui import viewfile
from ticket_queue.yamlsafe import load_yaml


def make(tmp_path: Path, text: str = "ticketctl:\n  default_site: main\n") -> Path:
    base = tmp_path / "cfg"
    base.mkdir(mode=0o700)
    return write_config(base, text)


def target(config: Path) -> Path:
    return config.parent / "config.d" / viewfile.NAME


def names(config: Path) -> list[str]:
    return [v.name for v in load_config(config).saved_views.views]


def test_add_writes_a_private_file_the_loader_reads(tmp_path: Path) -> None:
    config = make(tmp_path)
    cfg = load_config(config)
    viewfile.add(cfg.dropin_dir, "Mine open", "mine AND NOT blocked")
    assert names(config) == ["Mine open"]
    assert stat.S_IMODE(target(config).stat().st_mode) == 0o600
    assert stat.S_IMODE(target(config).parent.stat().st_mode) == 0o700
    left = sorted(p.name for p in target(config).parent.iterdir())
    assert left == [".50-views.lock", "50-views.yaml"]  # no temp file remains


def test_rename_and_delete(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "a", "mine")
    viewfile.add(d, "b", "blocked")
    viewfile.rename(d, "A", "alpha")  # names match ignoring case
    assert names(config) == ["alpha", "b"]
    viewfile.delete(d, "b")
    assert names(config) == ["alpha"]
    viewfile.delete(d, "alpha")
    assert names(config) == []


def test_a_name_is_stored_normalized_and_unicode_works(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "Cafe\u0301 \u4e2d\u6587", "mine")  # decomposed e + accent
    assert names(config) == ["Caf\u00e9 \u4e2d\u6587"]
    with pytest.raises(viewfile.ViewsFileError, match="already exists"):
        viewfile.add(d, "CAF\u00c9 \u4e2d\u6587", "mine")


@pytest.mark.parametrize("name", ["", " x", "a/b", "a\x1b", "x" * 41, "a'; --"])
def test_a_bad_name_writes_nothing(tmp_path: Path, name: str) -> None:
    config = make(tmp_path)
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(load_config(config).dropin_dir, name, "mine")
    assert not target(config).exists()


@pytest.mark.parametrize("query", ["", "status =", "x" * 1001, "mine\nAND blocked"])
def test_a_bad_query_writes_nothing(tmp_path: Path, query: str) -> None:
    config = make(tmp_path)
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(load_config(config).dropin_dir, "v", query)
    assert not target(config).exists()


def test_a_duplicate_or_a_name_other_files_hold_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "a", "mine")
    with pytest.raises(viewfile.ViewsFileError, match="already exists"):
        viewfile.add(d, "A", "blocked")
    with pytest.raises(viewfile.ViewsFileError, match="already exists"):
        viewfile.add(d, "other", "blocked", taken=frozenset({"other"}))
    viewfile.add(d, "b", "blocked")
    with pytest.raises(viewfile.ViewsFileError, match="already exists"):
        viewfile.rename(d, "b", "A")
    with pytest.raises(viewfile.ViewsFileError, match="already exists"):
        viewfile.rename(d, "b", "x", taken=frozenset({"x"}))
    viewfile.rename(d, "b", "B")  # a change of case alone is fine
    assert names(config) == ["a", "B"]


def test_the_cap_of_views_is_enforced(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    for i in range(50):
        viewfile.add(d, f"v{i}", "mine")
    with pytest.raises(viewfile.ViewsFileError, match="at most 50"):
        viewfile.add(d, "one more", "mine")
    assert len(names(config)) == 50


def test_a_missing_view_is_reported(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    with pytest.raises(viewfile.ViewsFileError, match="not in 50-views.yaml"):
        viewfile.delete(d, "nope")
    with pytest.raises(viewfile.ViewsFileError, match="not in 50-views.yaml"):
        viewfile.rename(d, "nope", "x")


def test_unknown_keys_comments_aside_and_untouched_entries_are_preserved(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    assert d is not None
    d.mkdir(mode=0o700)
    write_config(
        d,
        "# mine\nbrowse:\n  query: blocked\nfuture_key: {a: [1, 2]}\nviews:\n"
        "  - {name: keep, query: mine, extra: 1}\n  - 5\n  - {name: bad name!, query: mine}\n",
        viewfile.NAME,
    )
    viewfile.add(d, "new", "claimed")
    doc = load_yaml(target(config).read_text(encoding="utf-8"))
    assert doc["browse"] == {"query": "blocked"}
    assert doc["future_key"] == {"a": [1, 2]}
    assert doc["views"][:3] == [
        {"name": "keep", "query": "mine", "extra": 1},
        5,
        {"name": "bad name!", "query": "mine"},
    ]
    assert doc["views"][3] == {"name": "new", "query": "claimed"}
    assert list(doc)[:3] == ["browse", "future_key", "views"]  # key order is kept


def test_an_unparsable_file_is_never_clobbered(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    bad = write_config(d, "views: [unclosed\n", viewfile.NAME)
    before = bad.read_bytes()
    with pytest.raises(viewfile.ViewsFileError, match="not changed"):
        viewfile.add(d, "v", "mine")
    assert bad.read_bytes() == before


@pytest.mark.parametrize(
    "text", ["- a\n- b\n", "views: nonsense\n", "views: {a: 1}\n", "a: &x 1\nb: *x\n", "\x00"]
)
def test_a_file_of_the_wrong_shape_is_never_clobbered(tmp_path: Path, text: str) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    bad = write_config(d, text, viewfile.NAME)
    before = bad.read_bytes()
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(d, "v", "mine")
    assert bad.read_bytes() == before


def test_a_symlink_target_is_refused_and_not_followed(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    victim = tmp_path / "victim.yaml"
    victim.write_text("views: []\n")
    victim.chmod(0o600)
    os.symlink(victim, d / viewfile.NAME)
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(d, "v", "mine")
    assert victim.read_text() == "views: []\n"
    assert (d / viewfile.NAME).is_symlink()


def test_a_directory_or_fifo_at_the_target_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    (d / viewfile.NAME).mkdir()
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(d, "v", "mine")
    (d / viewfile.NAME).rmdir()
    os.mkfifo(d / viewfile.NAME)
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(d, "v", "mine")


def test_a_config_directory_open_to_others_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    d.chmod(0o777)
    with pytest.raises(viewfile.ViewsFileError, match="writable by others"):
        viewfile.add(d, "v", "mine")
    assert not (d / viewfile.NAME).exists()


def test_a_symlinked_config_directory_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    os.symlink(real, config.parent / "config.d")
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(config.parent / "config.d", "v", "mine")
    assert list(real.iterdir()) == []


def test_there_is_no_config_directory() -> None:
    with pytest.raises(viewfile.ViewsFileError, match="no config directory"):
        viewfile.add(None, "v", "mine")


def test_a_write_that_fails_between_the_temp_file_and_the_rename_leaves_the_file_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "old", "mine")
    before = target(config).read_bytes()

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "rename", boom)
    with pytest.raises(viewfile.ViewsFileError, match="cannot write"):
        viewfile.add(d, "new", "blocked")
    monkeypatch.undo()
    assert target(config).read_bytes() == before
    assert sorted(p.name for p in target(config).parent.iterdir()) == [
        ".50-views.lock",
        "50-views.yaml",
    ]  # the temp file is gone


def test_a_failure_while_writing_the_temp_file_leaves_the_file_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "old", "mine")
    before = target(config).read_bytes()
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "EIO")))
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(d, "new", "blocked")
    monkeypatch.undo()
    assert target(config).read_bytes() == before
    assert not (target(config).parent / ".50-views.tmp").exists()


def test_the_file_is_read_again_under_the_lock_so_a_concurrent_change_is_kept(
    tmp_path: Path,
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "first", "mine")
    # another instance adds a view after this one loaded its set; this one adds without it
    other = load_config(config)
    viewfile.add(d, "second", "blocked")
    viewfile.add(other.dropin_dir, "third", "claimed")
    assert names(config) == ["first", "second", "third"]


def test_a_second_writer_while_the_lock_is_held_is_refused(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    assert d is not None
    d.mkdir(mode=0o700)
    held = os.open(d / viewfile.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(viewfile.ViewsFileError, match="another instance"):
            viewfile.add(d, "v", "mine")
    finally:
        os.close(held)
    assert not (d / viewfile.NAME).exists()


def test_clean_stale_removes_a_leftover_temp_file_only_without_the_lock(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    tmp = d / viewfile.TMP
    tmp.write_text("junk")
    held = os.open(d / viewfile.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        viewfile.clean_stale(d)
        assert tmp.exists()
    finally:
        os.close(held)
    viewfile.clean_stale(d)
    assert not tmp.exists()


def test_clean_stale_creates_nothing_when_there_is_no_temp_file(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    viewfile.clean_stale(d)
    assert list(d.iterdir()) == []
    viewfile.clean_stale(config.parent / "nope")  # a missing directory is fine
    viewfile.clean_stale(None)


def test_injection_shaped_text_is_data_in_the_file(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    query = "text LIKE '%: {x}, !!python/object:os.system \"id\"%'"
    viewfile.add(d, "inj", query)
    assert [v.query for v in load_config(config).saved_views.views] == [query]


def test_an_invalid_entry_is_never_the_target_of_rename_delete_or_a_duplicate_check(
    tmp_path: Path,
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    (config.parent / "config.d").mkdir(mode=0o700)
    target(config).write_text(
        "views:\n"
        "  - {name: Foo, query: 'status ='}\n"  # invalid: the query does not parse
        "  - {name: foo, query: mine}\n"
        "  - {name: Bar, query: mine, extra: 1}\n"  # invalid: unknown key
        "  - {name: bar, query: blocked}\n"
    )
    target(config).chmod(0o600)
    viewfile.rename(d, "foo", "baz")
    viewfile.delete(d, "bar")
    viewfile.add(d, "Foo", "mine")  # no loaded view has this name
    doc = load_yaml(target(config).read_text())
    assert doc["views"] == [
        {"name": "Foo", "query": "status ="},
        {"name": "baz", "query": "mine"},
        {"name": "Bar", "query": "mine", "extra": 1},
        {"name": "Foo", "query": "mine"},
    ]
    assert names(config) == ["baz", "Foo"]


def test_the_cap_counts_the_views_of_other_files(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    others = frozenset(f"other{i}" for i in range(49))
    viewfile.add(d, "mine", "mine", taken=others)  # the 50th
    with pytest.raises(viewfile.ViewsFileError, match="at most 50"):
        viewfile.add(d, "one more", "mine", taken=others)
    assert names(config) == ["mine"]


def test_the_cap_ignores_invalid_entries_of_the_own_file(tmp_path: Path) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    (config.parent / "config.d").mkdir(mode=0o700)
    target(config).write_text("views:\n" + "  - 5\n" * 60)
    target(config).chmod(0o600)
    viewfile.add(d, "v", "mine")
    assert names(config) == ["v"]


@pytest.mark.parametrize("name", ["1e3", "5e-3", "0o17", "1E3", "123", "true", "1e3 x"])
def test_names_the_strict_loader_would_read_as_numbers_are_quoted_and_saved(
    tmp_path: Path, name: str
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, name, "mine")
    viewfile.add(d, "after", "blocked")  # the file written first must not block the next add
    assert names(config) == [name, "after"]


def test_a_directory_of_another_owner_is_refused_and_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make(tmp_path)
    d = config.parent / "config.d"
    d.mkdir(mode=0o700)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(d).st_uid + 1)
    with pytest.raises(viewfile.ViewsFileError, match="not owned by you"):
        viewfile.add(d, "v", "mine")
    assert not target(config).exists()


def test_a_views_file_of_another_owner_is_refused_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "old", "mine")
    before = target(config).read_bytes()
    real = os.geteuid()
    calls = {"n": 0}

    def euid() -> int:
        # the directory check comes first (its uid is real); every later check sees a stranger
        calls["n"] += 1
        return real if calls["n"] == 1 else real + 1

    monkeypatch.setattr(os, "geteuid", euid)
    with pytest.raises(viewfile.ViewsFileError):
        viewfile.add(d, "new", "blocked")
    monkeypatch.undo()
    assert target(config).read_bytes() == before
    assert not (target(config).parent / viewfile.TMP).exists()


def test_a_dump_that_would_not_load_back_is_refused_and_nothing_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make(tmp_path)
    d = load_config(config).dropin_dir
    viewfile.add(d, "old", "mine")
    before = target(config).read_bytes()
    monkeypatch.setattr(viewfile, "load_yaml", lambda text: {"views": []})
    with pytest.raises(viewfile.ViewsFileError, match="would not load back as written"):
        viewfile.add(d, "new", "blocked")
    monkeypatch.undo()
    assert target(config).read_bytes() == before
    assert sorted(p.name for p in target(config).parent.iterdir()) == [
        ".50-views.lock",
        "50-views.yaml",
    ]
