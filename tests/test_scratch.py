"""The sweep of stale ``tq-probe-*`` and ``tq-rerank-*`` scratch directories (issue #103).

Every directory is made in a private TMPDIR and aged with ``os.utime`` against a fixed ``NOW``;
no test reads the wall clock as an origin.
"""

from __future__ import annotations

import os
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ticket_queue import scratch

NOW = datetime(2031, 5, 17, 12, 0, 0, tzinfo=UTC)
OLD = timedelta(hours=25)
YOUNG = timedelta(hours=23)


@pytest.fixture
def tmpdir_(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "tmpdir"
    target.mkdir()
    monkeypatch.setenv("TMPDIR", str(target))
    monkeypatch.setattr("tempfile.tempdir", None)
    return target


def made(root: Path, name: str, age: timedelta = OLD) -> Path:
    path = root / name
    path.mkdir(mode=0o700)
    (path / "file").write_text("x")
    when = (NOW - age).timestamp()
    os.utime(path, (when, when))
    return path


def test_a_stale_probe_and_rerank_directory_are_removed(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    b = made(tmpdir_, "tq-rerank-0q9w8e7r")
    assert scratch.sweep(NOW) == (2, [])
    assert not a.exists() and not b.exists()


def test_a_dry_run_counts_and_removes_nothing(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    assert scratch.sweep(NOW, dry_run=True) == (1, [])
    assert a.exists()


def test_a_younger_directory_is_kept(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz", YOUNG)
    assert scratch.sweep(NOW) == (0, [])
    assert a.exists()


def test_a_directory_dated_in_the_future_is_kept(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz", -OLD)
    assert scratch.sweep(NOW) == (0, [])
    assert a.exists()


def test_the_age_is_the_directory_mtime_exactly_at_the_threshold(tmpdir_: Path) -> None:
    edge = made(tmpdir_, "tq-probe-edge0000", scratch.STALE_AFTER)
    over = made(tmpdir_, "tq-probe-over0000", scratch.STALE_AFTER + timedelta(seconds=1))
    assert scratch.sweep(NOW) == (1, [])
    assert edge.exists() and not over.exists()


def test_a_symlink_with_the_name_is_never_followed(tmpdir_: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep")
    when = (NOW - OLD).timestamp()
    os.utime(outside, (when, when))
    link = tmpdir_ / "tq-probe-ab12_xyz"
    link.symlink_to(outside, target_is_directory=True)
    os.utime(link, (when, when), follow_symlinks=False)
    assert scratch.sweep(NOW) == (0, [])
    assert link.is_symlink()
    assert (outside / "precious").read_text() == "keep"


def test_a_dangling_symlink_and_a_regular_file_with_the_name_are_left(tmpdir_: Path) -> None:
    link = tmpdir_ / "tq-probe-ab12_xyz"
    link.symlink_to(tmpdir_ / "nowhere")
    plain = tmpdir_ / "tq-rerank-ab12_xyz"
    plain.write_text("x")
    when = (NOW - OLD).timestamp()
    os.utime(plain, (when, when))
    assert scratch.sweep(NOW) == (0, [])
    assert link.is_symlink() and plain.read_text() == "x"


@pytest.mark.parametrize(
    "name",
    [
        "tq-probe-abc",  # too short
        "tq-probe-abcdefghi",  # too long
        "tq-probe-ABCD1234",  # mkdtemp never makes upper case
        "tq-probe-ab12-xyz",  # a dash is not in its alphabet
        "tq-probe-ab12_xy.",  # a dot is not either
        "tq-probes-ab12_xyz",
        "tq-probe-",
        "xtq-probe-ab12_xyz",
        "tq-probe-ab12_xyz.bak",
        "tq-rerank-ab12_xyz ",
        "tq-other-ab12_xyz",
        "tq-probe-ab12_xyé",
    ],
)
def test_names_that_only_resemble_the_prefix_are_left(tmpdir_: Path, name: str) -> None:
    a = made(tmpdir_, name)
    assert scratch.sweep(NOW) == (0, [])
    assert a.exists()


def test_only_the_scratch_root_is_scanned_not_a_subdirectory(tmpdir_: Path) -> None:
    sub = tmpdir_ / "sub"
    sub.mkdir()
    deep = made(sub, "tq-probe-ab12_xyz")
    assert scratch.sweep(NOW) == (0, [])
    assert deep.exists()


def test_a_directory_of_another_user_is_left(
    tmpdir_: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    monkeypatch.setattr(scratch, "_my_uid", lambda: os.getuid() + 1)
    assert scratch.sweep(NOW) == (0, [])
    assert a.exists()


def test_a_directory_with_a_live_owner_is_left_until_the_owner_lets_go(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-rerank-ab12_xyz")
    with scratch.hold(str(a)):
        assert scratch.sweep(NOW) == (0, [])
        assert a.exists()
        assert scratch.sweep(NOW, dry_run=True) == (0, [])
    assert scratch.sweep(NOW) == (1, [])
    assert not a.exists()


def test_a_hold_that_cannot_open_the_path_does_not_raise(tmpdir_: Path) -> None:
    with scratch.hold(str(tmpdir_ / "missing")):
        pass


def test_nested_symlinks_inside_a_stale_directory_are_unlinked_not_followed(
    tmpdir_: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep")
    target_file = tmp_path / "target.txt"
    target_file.write_text("keep")
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    (a / "dirlink").symlink_to(outside, target_is_directory=True)
    (a / "filelink").symlink_to(target_file)
    sub = a / "sub"
    sub.mkdir()
    (sub / "up").symlink_to(tmpdir_, target_is_directory=True)
    assert scratch.sweep(NOW) == (1, [])
    assert not a.exists()
    assert (outside / "precious").read_text() == "keep"
    assert target_file.read_text() == "keep"
    assert tmpdir_.is_dir()


NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")


def test_a_removal_that_fails_is_a_note_and_never_raises(
    tmpdir_: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = made(tmpdir_, "tq-rerank-ab12_xyz")
    other = made(tmpdir_, "tq-probe-ab12_xyz")
    (other / "file").unlink()  # nothing to unlink there

    def refuse(path: str, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "unlink", refuse)
    count, notes = scratch.sweep(NOW, root=str(tmpdir_))  # gettempdir itself unlinks a probe file
    assert count == 1  # the empty directory still went
    assert not other.exists() and locked.exists()
    assert notes == ["could not remove the scratch directory tq-rerank-ab12_xyz: Permission denied"]


@NOT_ROOT
def test_a_read_only_subtree_is_made_writable_and_removed(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    deep = a / "one" / "two"
    deep.mkdir(parents=True)
    (deep / "f").write_text("x")
    for d in (deep, a / "one"):
        d.chmod(0o500)
    (a / "locked").mkdir()
    (a / "locked" / "g").write_text("x")
    (a / "locked").chmod(0)
    assert scratch.sweep(NOW) == (1, [])
    assert not a.exists()


@NOT_ROOT
def test_a_read_only_root_is_removed(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    when = (NOW - OLD).timestamp()
    a.chmod(0o500)
    os.utime(a, (when, when))
    assert scratch.sweep(NOW) == (1, [])
    assert not a.exists()


@NOT_ROOT
def test_a_root_that_cannot_be_opened_is_a_note_and_stays(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    when = (NOW - OLD).timestamp()
    a.chmod(0)
    try:
        assert scratch.sweep(NOW) == (
            0,
            ["could not remove the scratch directory tq-probe-ab12_xyz: Permission denied"],
        )
    finally:
        a.chmod(0o700)
        os.utime(a, (when, when))
    assert a.exists()


@NOT_ROOT
def test_a_link_inside_a_read_only_tree_is_not_followed_or_chmodded(
    tmpdir_: Path, tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious").write_text("keep")
    victim.chmod(0o500)
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    sub = a / "sub"
    sub.mkdir()
    (sub / "dirlink").symlink_to(victim, target_is_directory=True)
    sub.chmod(0o500)
    try:
        assert scratch.sweep(NOW) == (1, [])
        assert not a.exists()
        assert stat.S_IMODE(victim.stat().st_mode) == 0o500
        assert (victim / "precious").read_text() == "keep"
    finally:
        victim.chmod(0o700)


def test_a_directory_replaced_after_the_check_is_kept(
    tmpdir_: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    real = os.lstat

    def stale(path: object, *args: object, **kwargs: object) -> os.stat_result:
        result = real(path, *args, **kwargs)  # type: ignore[arg-type]
        if path == "tq-probe-ab12_xyz":
            fields = list(result)
            fields[1] += 1  # st_ino
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "lstat", stale)
    assert scratch.sweep(NOW) == (0, [])
    assert a.exists() and (a / "file").exists()


def test_a_missing_or_unlistable_root_is_not_an_error(tmp_path: Path) -> None:
    assert scratch.sweep(NOW, root=str(tmp_path / "missing")) == (0, [])
    plain = tmp_path / "file"
    plain.write_text("x")
    assert scratch.sweep(NOW, root=str(plain)) == (0, [])


def test_the_hold_survives_the_directory_being_removed_by_its_owner(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    with scratch.hold(str(a)):
        for child in a.iterdir():
            child.unlink()
        a.rmdir()
    assert not a.exists()


def _scratch_with_link_to(tmpdir_: Path, tmp_path: Path) -> tuple[Path, Path]:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious").write_text("keep")
    victim.chmod(0o500)
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    (a / "dirlink").symlink_to(victim, target_is_directory=True)
    return a, victim


@NOT_ROOT
def test_a_link_that_looks_like_a_directory_is_never_followed_or_chmodded(
    tmpdir_: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, victim = _scratch_with_link_to(tmpdir_, tmp_path)
    real = os.lstat

    def lying(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if path == "dirlink":
            return real(victim)
        return real(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", lying)
    try:
        total, notes = scratch.sweep(NOW)
        assert total == 0 and len(notes) == 1
        assert a.exists()
        assert stat.S_IMODE(victim.stat().st_mode) == 0o500
        assert (victim / "precious").read_text() == "keep"
    finally:
        victim.chmod(0o700)


@NOT_ROOT
def test_a_very_deep_tree_does_not_raise(tmpdir_: Path) -> None:
    a = made(tmpdir_, "tq-probe-ab12_xyz")
    fd = os.open(a, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(1500):
            os.mkdir("d", dir_fd=fd)
            nxt = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
    finally:
        os.close(fd)
    when = (NOW - OLD).timestamp()
    os.utime(a, (when, when))
    total, notes = scratch.sweep(NOW)
    assert (total, notes) == (1, []) or (total == 0 and len(notes) == 1)
    assert (not a.exists()) == (total == 1)
    # clean the remainder, if any, without recursion limits
    if a.exists():
        shutil.rmtree(a, ignore_errors=True)


@NOT_ROOT
def test_an_unexpected_exception_is_a_note_and_the_next_directory_is_swept(
    tmpdir_: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = made(tmpdir_, "tq-probe-aaaaaaaa")
    second = made(tmpdir_, "tq-probe-bbbbbbbb")
    real = scratch._empty
    calls: list[int] = []

    def flaky(fd: int) -> None:
        calls.append(fd)
        if len(calls) == 1:
            raise RuntimeError("boom")
        real(fd)

    monkeypatch.setattr(scratch, "_empty", flaky)
    assert scratch.sweep(NOW) == (
        1,
        ["could not remove the scratch directory tq-probe-aaaaaaaa: boom"],
    )
    assert first.exists() and not second.exists()


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_a_signal_style_base_exception_still_propagates(
    tmpdir_: Path, monkeypatch: pytest.MonkeyPatch, exc: type[BaseException]
) -> None:
    made(tmpdir_, "tq-probe-ab12_xyz")

    def interrupted(fd: int) -> None:
        raise exc()

    monkeypatch.setattr(scratch, "_empty", interrupted)
    with pytest.raises(exc):
        scratch.sweep(NOW)
