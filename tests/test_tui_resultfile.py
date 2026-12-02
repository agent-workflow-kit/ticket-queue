"""``--result-file`` start-time checks (issue #39; docs/interface.md, TUI, Result file)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ticket_queue.exitcodes import TqError
from ticket_queue.tui import resultfile

GOOD = {"intent": "start", "selected": [{"key": "AB-1", "site": "main", "board": None}]}


def _refused(path: Path) -> TqError:
    with pytest.raises(TqError) as caught:
        resultfile.prepare(str(path))
    assert caught.value.code == "invalid_argument"
    return caught.value


def test_a_missing_file_in_a_writable_directory_is_fine(tmp_path: Path) -> None:
    resultfile.prepare(str(tmp_path / "out.json"))


def test_an_empty_file_is_removed(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.write_bytes(b"")
    resultfile.prepare(str(target))
    assert not target.exists()


def test_a_valid_document_is_removed(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    resultfile.prepare(str(target))
    assert not target.exists()


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"intent": "start", "selected": []}',
        '{"intent": "x", "selected": []}',
        '{"intent": "back", "selected": [], "extra": 1}',
        '{"intent": "back", "selected": [{"key": "AB-1"}]}',
    ],
)
def test_an_invalid_document_is_refused_and_kept(tmp_path: Path, text: str) -> None:
    target = tmp_path / "out.json"
    target.write_text(text, encoding="utf-8")
    assert _refused(target).reason == "result_file_exists"
    assert target.exists()


def test_an_oversized_file_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.write_bytes(b" " * (resultfile.CAP + 1))
    assert _refused(target).reason == "result_file_exists"


def test_a_symlink_is_refused_and_not_followed(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text(json.dumps(GOOD), encoding="utf-8")
    link = tmp_path / "out.json"
    link.symlink_to(real)
    assert _refused(link).reason == "result_file_exists"
    assert real.exists() and link.is_symlink()


def test_a_directory_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.mkdir()
    assert _refused(target).reason == "result_file_exists"


def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    os.mkfifo(target)
    assert _refused(target).reason == "result_file_exists"


def test_a_file_of_another_user_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "out.json"
    target.write_bytes(b"")
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(target).st_uid + 1)
    assert _refused(target).reason == "result_file_exists"


def test_a_missing_directory_is_refused(tmp_path: Path) -> None:
    error = _refused(tmp_path / "nope" / "out.json")
    assert error.reason is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_an_unwritable_directory_is_refused(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        assert _refused(locked / "out.json").reason is None
    finally:
        locked.chmod(0o700)


def test_the_message_sanitizes_the_path(tmp_path: Path) -> None:
    target = tmp_path / "bad\x1b[31mname.json"
    target.write_text("junk", encoding="utf-8")
    assert "\x1b" not in _refused(target).message
