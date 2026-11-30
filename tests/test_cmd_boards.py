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


# --- stored state (issue #21) ---------------------------------------------------------------

from datetime import UTC, datetime, timedelta  # noqa: E402

from ticket_queue.store import Store, format_ts  # noqa: E402

from .fakes import FakeBins, ticket  # noqa: E402
from .refreshhelpers import config as refresh_config  # noqa: E402
from .refreshhelpers import seed_pool  # noqa: E402


def test_boards_read_the_refreshed_state(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = refresh_config(tmp_path)
    assert run(capsys, cfg, "refresh")[0] == 0
    code, body = run_json(capsys, cfg, "boards")
    assert code == 0
    validate_against("cli/boards.json", body)
    main = next(b for b in body["boards"] if b["board"] == "main")
    assert (main["status"], main["stale"], main["pool"], main["warnings"]) == ("ok", False, 2, [])
    assert main["last_full_at"] is not None and main["retry_after"] is None
    off = next(b for b in body["boards"] if b["board"] == "off")
    assert off["status"] == "excluded" and off["stale"] is False
    assert body["stale"] is False and body["complete"] is True


def test_a_board_goes_stale_after_stale_after(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = refresh_config(tmp_path)
    run(capsys, cfg, "refresh")
    old = format_ts(datetime.now(UTC) - timedelta(minutes=31))
    with Store.open() as s, s.write() as tx:
        tx.conn.execute("UPDATE boards SET last_refresh_at = ? WHERE name = 'main'", (old,))
    _, body = run_json(capsys, cfg, "boards")
    stale = {b["board"]: b["stale"] for b in body["boards"]}
    assert stale == {"main": True, "off": False, "second": False} and body["stale"] is True


def test_a_failed_board_shows_error_retry_after_and_marks_the_output_incomplete(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from .test_failures import canned, err

    seed_pool(
        fakebin,
        responses=[
            {**canned(12, err("rate_limited", retry=90)), "match": ["search", "--project=APP"]}
        ],
    )
    cfg = refresh_config(tmp_path)
    assert run(capsys, cfg, "refresh")[0] == 12
    code, body = run_json(capsys, cfg, "boards")
    assert code == 0  # boards exits 0 whenever config and store can be read
    main = next(b for b in body["boards"] if b["board"] == "main")
    assert main["status"] == "refresh_failed" and main["error"]["code"] == "lower_failed"
    assert 0 < main["retry_after"] <= 90 and main["lower_error"]["code"] == "rate_limited"
    assert body["complete"] is False
    validate_against("cli/boards.json", body)


def test_estimate_ambiguous_and_me_unknown_are_board_warnings(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1", estimate=None, incomplete=["estimate"])])
    cfg = refresh_config(tmp_path)
    run(capsys, cfg, "refresh", "--board", "main")
    _, body = run_json(capsys, cfg, "boards")
    main = next(b for b in body["boards"] if b["board"] == "main")
    assert {"estimate_ambiguous"} <= {w["code"] for w in main["warnings"]}
    seed_pool(fakebin)  # the fake now has an account: whoami is stored by the next refresh
    run(capsys, cfg, "refresh", "--board", "main", "--full")
    _, body = run_json(capsys, cfg, "boards")
    main = next(b for b in body["boards"] if b["board"] == "main")
    assert main["warnings"] == []


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")) if root.exists() else []


def test_boards_on_a_fresh_state_dir_creates_nothing_and_keeps_the_short_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    root = Path(os.environ["XDG_STATE_HOME"])
    cfg = write_config(tmp_path, TWO_BOARDS)
    before = _tree(root)
    code, body = run_json(capsys, cfg, "boards")
    assert code == 0 and _tree(root) == before and not (root / "ticket-queue").exists()
    assert all(b["warnings"] == [] for b in body["boards"])  # no store: nothing is known to warn


def test_boards_leave_a_populated_store_byte_identical(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_queue import statedir

    seed_pool(fakebin)
    cfg = refresh_config(tmp_path)
    run(capsys, cfg, "refresh")
    files = sorted(statedir.state_directory().iterdir())
    before = {p.name: p.read_bytes() for p in files}
    assert run(capsys, cfg, "boards")[0] == 0
    assert {p.name: p.read_bytes() for p in sorted(statedir.state_directory().iterdir())} == before


def test_an_existing_store_without_an_account_still_warns_me_unknown(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from .test_failures import canned, err

    seed_pool(fakebin, responses=[{**canned(12, err("unavailable")), "match": ["whoami"]}])
    cfg = refresh_config(tmp_path)
    run(capsys, cfg, "refresh")
    _, body = run_json(capsys, cfg, "boards")
    main = next(b for b in body["boards"] if b["board"] == "main")
    assert "me_unknown" in [w["code"] for w in main["warnings"]]
