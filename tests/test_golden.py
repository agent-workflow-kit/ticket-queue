from pathlib import Path

import pytest

from tests.golden import UPDATE_ENV, assert_golden


def test_matching_golden_passes(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    assert_golden("a.txt", "hello\n", directory=tmp_path)


def test_differing_golden_fails(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="differs"):
        assert_golden("a.txt", "bye\n", directory=tmp_path)


def test_missing_golden_fails_and_names_update_variable(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match=UPDATE_ENV):
        assert_golden("nope.txt", "x", directory=tmp_path)


def test_update_mode_writes_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(UPDATE_ENV, "1")
    assert_golden("new.txt", "fresh\n", directory=tmp_path)
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "fresh\n"


def test_name_escaping_the_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        assert_golden("../evil.txt", "x", directory=tmp_path)


def test_crlf_content_round_trips_in_update_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(UPDATE_ENV, "1")
    assert_golden("crlf.txt", "a\r\nb\r\n", directory=tmp_path)
    assert (tmp_path / "crlf.txt").read_bytes() == b"a\r\nb\r\n"
    monkeypatch.delenv(UPDATE_ENV)
    assert_golden("crlf.txt", "a\r\nb\r\n", directory=tmp_path)


def test_lf_only_golden_does_not_match_crlf_actual(tmp_path: Path) -> None:
    (tmp_path / "lf.txt").write_bytes(b"a\nb\n")
    with pytest.raises(AssertionError, match="differs"):
        assert_golden("lf.txt", "a\r\nb\r\n", directory=tmp_path)
