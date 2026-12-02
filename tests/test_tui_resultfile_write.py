"""Writing the result file (issue #41): schema, mode, atomicity, links, races, hygiene."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.helpers import validate_against
from ticket_queue.exitcodes import TqError
from ticket_queue.tui import resultfile

SEL = {"key": "AB-1", "site": "main", "board": "b1"}


def doc(intent: str = "start", selected: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return resultfile.build(intent, [SEL] if selected is None else selected)


def test_a_start_document_is_written_whole_mode_0600(tmp_path: Path) -> None:
    path = tmp_path / "out.json"
    resultfile.write(str(path), doc())
    assert json.loads(path.read_text()) == {"intent": "start", "selected": [SEL]}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    validate_against("cli/browse-result.json", json.loads(path.read_text()))
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]  # no temp file left


def test_the_mode_is_0600_whatever_the_umask(tmp_path: Path) -> None:
    old = os.umask(0)
    try:
        resultfile.write(str(tmp_path / "o.json"), doc("back", []))
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "o.json").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "intent,selected",
    [
        ("back", []),
        ("open", []),
        ("open", [SEL]),
        ("start", [SEL]),
        ("start", [{"key": "AB-1", "site": "main", "board": None}]),
    ],
)
def test_every_valid_document_validates_against_the_schema(
    tmp_path: Path, intent: str, selected: list[dict[str, Any]]
) -> None:
    d = resultfile.build(intent, selected)
    validate_against("cli/browse-result.json", d)
    resultfile.write(str(tmp_path / "o.json"), d)


HOSTILE: list[dict[str, Any]] = [
    {"intent": "start", "selected": []},
    {"intent": "start", "selected": [SEL, SEL]},
    {"intent": "quit", "selected": []},
    {"intent": "back", "selected": [{**SEL, "key": "ab-1"}]},
    {"intent": "back", "selected": [{**SEL, "key": "A" * 200 + "-1"}]},
    {"intent": "back", "selected": [{**SEL, "site": "-x"}]},
    {"intent": "back", "selected": [{**SEL, "site": "a\x1bb"}]},
    {"intent": "back", "selected": [{**SEL, "board": "Bad Board"}]},
    {"intent": "back", "selected": [{**SEL, "board": "b‮"}]},
    {"intent": "back", "selected": [{**SEL, "title": "text"}]},
    {"intent": "back", "selected": [{"key": "AB-1", "site": "main"}]},
    {"intent": "back", "selected": "AB-1"},
    {"intent": "back"},
    {"intent": "back", "selected": [], "extra": 1},
]


@pytest.mark.parametrize("bad", HOSTILE)
def test_a_document_the_schema_refuses_is_never_written(
    tmp_path: Path, bad: dict[str, Any]
) -> None:
    with pytest.raises(jsonschema.ValidationError):
        validate_against("cli/browse-result.json", bad)  # the schema really refuses it
    with pytest.raises(TqError):
        resultfile.write(str(tmp_path / "o.json"), bad)
    assert list(tmp_path.iterdir()) == []


def test_a_key_with_a_trailing_newline_is_never_written(tmp_path: Path) -> None:
    bad = {"intent": "back", "selected": [{**SEL, "key": "AB-1\n"}]}  # `$` would let it by
    with pytest.raises(TqError):
        resultfile.write(str(tmp_path / "o.json"), bad)
    with pytest.raises(ValueError):
        resultfile.build("back", bad["selected"])  # type: ignore[arg-type]


def test_build_refuses_what_the_schema_refuses() -> None:
    with pytest.raises(ValueError):
        resultfile.build("start", [])
    with pytest.raises(ValueError):
        resultfile.build("back", [{**SEL, "key": "bad key"}])


def test_a_symlink_target_is_refused_and_never_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "out.json"
    link.symlink_to(victim)
    with pytest.raises(TqError):
        resultfile.write(str(link), doc())
    assert victim.read_text() == "keep" and link.is_symlink()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.json", "victim"]


@pytest.mark.parametrize("kind", ["dir", "fifo"])
def test_a_non_regular_target_is_refused(tmp_path: Path, kind: str) -> None:
    target = tmp_path / "out.json"
    if kind == "dir":
        target.mkdir()
    else:
        os.mkfifo(target)
    with pytest.raises(TqError):
        resultfile.write(str(target), doc())
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]


def test_a_symlink_swapped_in_after_the_check_is_replaced_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    path = tmp_path / "out.json"

    def swap() -> None:
        path.symlink_to(victim)

    monkeypatch.setattr(resultfile, "_before_rename", swap)
    try:
        resultfile.write(str(path), doc())
    except TqError:
        pass  # refusing is as safe as replacing
    assert victim.read_text() == "keep"
    assert not path.is_symlink() or path.resolve() == victim.resolve()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_a_regular_file_owned_by_the_user_is_replaced_atomically(tmp_path: Path) -> None:
    path = tmp_path / "o.json"
    path.write_text("old")
    resultfile.write(str(path), doc())
    assert json.loads(path.read_text())["intent"] == "start"


def test_an_unwritable_or_missing_parent_is_an_error_not_a_crash(tmp_path: Path) -> None:
    with pytest.raises(TqError) as caught:
        resultfile.write(str(tmp_path / "nope" / "o.json"), doc())
    assert caught.value.code == "unavailable"
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as a user that ignores directory modes")
        with pytest.raises(TqError):
            resultfile.write(str(ro / "o.json"), doc())
    finally:
        ro.chmod(0o700)


def test_a_failure_while_writing_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(resultfile, "_before_rename", boom)
    with pytest.raises(TqError):
        resultfile.write(str(tmp_path / "o.json"), doc())
    assert list(tmp_path.iterdir()) == []


def test_a_path_with_hostile_text_is_sanitized_in_the_error(tmp_path: Path) -> None:
    bad = str(tmp_path / "no\x1b]0;x\x07dir" / "o.json")
    with pytest.raises(TqError) as caught:
        resultfile.write(bad, doc())
    assert "\x1b" not in caught.value.message and "\x07" not in caught.value.message


def test_discard_removes_only_the_file_that_was_written(tmp_path: Path) -> None:
    path = tmp_path / "o.json"
    written = resultfile.write(str(path), doc())
    resultfile.discard(str(path), written)
    assert not path.exists()
    first = tmp_path / "first"
    path.write_text("x")
    resultfile.discard(str(path), (written[0], written[1] + 10**6))  # another inode: kept
    assert path.read_text() == "x"
    first.write_text("someone else's")
    os.replace(first, path)
    resultfile.discard(str(path), (0, 0))
    assert path.read_text() == "someone else's"
    resultfile.discard(str(tmp_path / "missing"), written)  # a missing file is fine
