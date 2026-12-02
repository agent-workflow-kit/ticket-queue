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
        '{"intent": "back", "selected": [{"key": "ab-1", "site": "main", "board": null}]}',
        '{"intent": "back", "selected": [{"key": "AB-1\\n", "site": "main", "board": null}]}',
        '{"intent": "back", "selected": [{"key": "A-1", "site": "-x", "board": null}]}',
        '{"intent": "back", "selected": [{"key": "A-1", "site": "a b", "board": null}]}',
        '{"intent": "back", "selected": [{"key": "A-1", "site": "main", "board": "Main"}]}',
        '{"intent": "back", "selected": [{"key": "A-1", "site": "main", "board": "1a"}]}',
        '{"intent": "start", "selected": [{"key": "A-1", "site": "m", "board": null},'
        ' {"key": "A-2", "site": "m", "board": null}]}',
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


def test_a_valid_document_with_a_board_and_several_opens_is_accepted() -> None:
    doc = {
        "intent": "open",
        "selected": [
            {"key": "AB_C-12", "site": "Main-1", "board": "dev_board"},
            {"key": "Z-9", "site": "x", "board": None},
        ],
    }
    assert resultfile.valid_document(doc)
    assert resultfile.valid_document({"intent": "back", "selected": []})


def test_the_id_limits_follow_the_schema() -> None:
    def one(key: str = "A-1", site: str = "m", board: str | None = None) -> dict[str, object]:
        return {"intent": "back", "selected": [{"key": key, "site": site, "board": board}]}

    assert resultfile.valid_document(one(key="A" * 126 + "-1"))  # 128 characters
    assert not resultfile.valid_document(one(key="A" * 127 + "-1"))
    assert resultfile.valid_document(one(site="s" * 64))
    assert not resultfile.valid_document(one(site="s" * 65))
    assert resultfile.valid_document(one(board="b" * 64))
    assert not resultfile.valid_document(one(board="b" * 65))


def test_a_path_swapped_after_the_check_is_not_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("precious", encoding="utf-8")

    def swap() -> None:
        os.unlink(target)
        os.rename(other, target)

    monkeypatch.setattr(resultfile, "_before_remove", swap)
    assert _refused(target).reason == "result_file_exists"
    assert target.read_text(encoding="utf-8") == "precious"
