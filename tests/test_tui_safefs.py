"""``safefs`` helpers (issue #39)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from ticket_queue.tui import safefs


def test_created_parents_are_private_even_under_a_group_writable_umask(tmp_path: Path) -> None:
    old = os.umask(0o002)
    try:
        fd = safefs.open_dir(tmp_path / "a" / "b" / "state", create=True)
        os.close(fd)
    finally:
        os.umask(old)
    for sub in ("a", "a/b", "a/b/state"):
        assert stat.S_IMODE((tmp_path / sub).stat().st_mode) == 0o700, sub


def test_an_existing_parent_keeps_its_mode(tmp_path: Path) -> None:
    parent = tmp_path / "p"
    parent.mkdir(mode=0o750)
    parent.chmod(0o750)
    os.close(safefs.open_dir(parent / "d", create=True))
    assert stat.S_IMODE(parent.stat().st_mode) == 0o750


def test_remove_deletes_an_empty_directory_and_reports_a_full_one(tmp_path: Path) -> None:
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        (tmp_path / "e").mkdir()
        safefs.remove(fd, "e")
        assert not (tmp_path / "e").exists()
        (tmp_path / "f").mkdir()
        (tmp_path / "f" / "x").write_text("x", encoding="utf-8")
        with pytest.raises(OSError) as caught:
            safefs.remove(fd, "f")
        assert caught.value.filename == "f"
    finally:
        os.close(fd)


def test_remove_reports_the_original_permission_error_for_a_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "f").write_text("x", encoding="utf-8")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    real = os.unlink

    def refuse(name: str, *, dir_fd: int | None = None) -> None:
        raise PermissionError(1, "Operation not permitted", name)

    monkeypatch.setattr(safefs.os, "unlink", refuse)
    try:
        with pytest.raises(PermissionError) as caught:
            safefs.remove(fd, "f")
        assert caught.value.filename == "f"
    finally:
        monkeypatch.setattr(safefs.os, "unlink", real)
        os.close(fd)
