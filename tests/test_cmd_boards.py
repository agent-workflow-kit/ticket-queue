"""``boards``: the configured boards in config order (issue #10; the store arrives with #11)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.cmdhelpers import TWO_BOARDS, run, run_json, write_config
from tests.golden import assert_golden
from tests.helpers import validate_against


def test_boards_json_matches_golden_and_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    code, out, _ = run(capsys, config, "boards", "--json")
    assert code == 0
    assert_golden("boards.json", out)
    import json

    validate_against("cli/boards.json", json.loads(out))


def test_boards_keep_config_order_and_fill_the_default_site(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    _, body = run_json(capsys, config, "boards")
    assert [b["board"] for b in body["boards"]] == ["zeta", "alpha", "mid"]
    assert [b["site"] for b in body["boards"]] == ["main", "other", "main"]
    assert body["count"] == 3


def test_a_disabled_board_is_excluded_and_never_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    _, body = run_json(capsys, config, "boards")
    alpha = next(b for b in body["boards"] if b["board"] == "alpha")
    assert alpha["status"] == "excluded"
    assert alpha["stale"] is False
    assert body["refreshed_at"] == {"zeta": None, "alpha": None, "mid": None}


def test_an_enabled_board_with_no_refresh_yet_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    _, body = run_json(capsys, config, "boards")
    zeta = body["boards"][0]
    assert (zeta["status"], zeta["refreshed_at"], zeta["stale"]) == ("ok", None, True)
    assert body["stale"] is True


def test_only_excluded_boards_make_the_output_fresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        "ticketctl: {default_site: s}\nboards:\n  a: {enabled: false, source: {query: q}}\n",
    )
    _, body = run_json(capsys, config, "boards")
    assert body["stale"] is False and body["complete"] is True


def test_no_boards_is_an_empty_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = write_config(tmp_path, "")
    code, body = run_json(capsys, config, "boards")
    assert code == 0
    assert body["boards"] == [] and body["count"] == 0
    validate_against("cli/boards.json", body)


def test_site_flag_selects_the_boards_on_that_site(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    _, body = run_json(capsys, config, "boards", "--site", "other")
    assert [b["board"] for b in body["boards"]] == ["alpha"]
    assert body["count"] == 1 and list(body["refreshed_at"]) == ["alpha"]


def test_source_is_the_configured_source_without_unset_forms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    _, body = run_json(capsys, config, "boards")
    assert body["boards"][0]["source"] == {"query": "mine"}
    assert body["boards"][1]["source"] == {"projects": ["ABC"]}


def test_rerank_field_follows_the_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = write_config(
        tmp_path,
        "ticketctl: {default_site: s}\nrerank: {enabled: true}\nboards:\n"
        "  a: {source: {query: q}}\n  b: {source: {query: q}, rerank: {enabled: false}}\n",
    )
    _, body = run_json(capsys, config, "boards")
    assert [b["rerank"] for b in body["boards"]] == ["none", "off"]


def test_text_output_lists_one_line_per_board(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, TWO_BOARDS)
    code, out, err = run(capsys, config, "boards")
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert len(lines) == 3
    assert lines[1].split() == ["alpha", "other", "excluded", "-"]
    assert_golden("boards.txt", out)


def test_invalid_config_exits_2_naming_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path, "boards:\n  a: {source: {query: q}, weights: {priority: 5000}, site: s}\n"
    )
    code, body = run_json(capsys, config, "boards")
    assert code == 2
    assert "boards.a.weights.priority" in body["error"]["message"]
