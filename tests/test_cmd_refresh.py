"""The ``refresh`` command: output, dry run, failures, leases, exit codes (issue #21)."""
# ruff: noqa: E501

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import boardrun, cmd_refresh, leases, statedir
from ticket_queue.store import Store

from .cmdhelpers import run
from .fakes import FakeBins, ticket
from .golden import assert_golden
from .helpers import clean_env, validate_against
from .refreshhelpers import (
    CONFIG,
    Clock,
    board,
    config,
    dump,
    log_records,
    refresh,
    rows,
    seed_pool,
    state_db,
)
from .test_failures import canned, err

# --- output ------------------------------------------------------------------------------------


def test_first_refresh_output_matches_schema_and_golden(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Clock(monkeypatch)
    seed_pool(fakebin)
    cfg = config(tmp_path)
    code, body, _ = refresh(capsys, cfg)
    assert code == 0
    validate_against("cli/refresh.json", body)
    assert body["mode"] == "full" and body["dry_run"] is False and body["complete"] is True
    assert [b["board"] for b in body["boards"]] == ["main", "second"]  # the excluded one is out
    main = board(body, "main")
    assert (main["status"], main["fetch"], main["mode"], main["already_running"]) == (
        "ok",
        "complete",
        "full",
        False,
    )
    assert main["counts"]["fetched"] == 2 and main["counts"]["upserted"] == 2
    assert main["stale"] is False and main["refreshed_at"] == "2026-11-29T12:00:00Z"
    for b in body["boards"]:
        b["duration_ms"] = 0  # wall-clock noise
    assert_golden("refresh.json", json.dumps(body, sort_keys=True) + "\n")


def test_second_refresh_is_incremental_and_a_mixed_run_says_mixed(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    seed_pool(fakebin)
    cfg = config(tmp_path)
    refresh(capsys, cfg, "--board", "main")
    clock.advance(minutes=5)
    code, body, _ = refresh(capsys, cfg)
    assert code == 0
    assert board(body, "main")["mode"] == "incremental"
    assert board(body, "second")["mode"] == "full"
    assert body["mode"] == "mixed"
    clock.advance(minutes=5)
    _, body, _ = refresh(capsys, cfg)
    assert body["mode"] == "incremental"
    clock.advance(minutes=5)
    _, body, _ = refresh(capsys, cfg, "--full")
    assert body["mode"] == "full"


def test_no_selected_board_means_mode_null_and_exit_0(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(
        tmp_path,
        CONFIG.replace("  main:\n", "  main:\n    enabled: false\n").replace(
            "  second:\n", "  second:\n    enabled: false\n"
        ),
    )
    code, body, _ = refresh(capsys, cfg)
    assert code == 0 and body["mode"] is None and body["boards"] == []
    validate_against("cli/refresh.json", body)
    assert not [a for a in fakebin.argvs("ticketctl") if "search" in a]


def test_text_output_is_one_line_per_board(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    code, out, _ = run(capsys, config(tmp_path), "refresh")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].startswith("main ok full complete") and lines[1].startswith(
        "second ok full complete"
    )


# --- board selection ---------------------------------------------------------------------------


def test_unknown_and_excluded_boards_exit_10(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    code, out, _ = run(capsys, cfg, "refresh", "--json", "--board", "nope")
    assert code == 10 and json.loads(out)["error"]["code"] == "not_found"
    code, out, _ = run(capsys, cfg, "refresh", "--json", "--board", "off")
    assert code == 10 and "excluded" in json.loads(out)["error"]["message"]
    assert not fakebin.argvs("ticketctl")  # nothing was called


@pytest.mark.parametrize("name", ["a\x00b", "a\nb", "A", "x" * 65, "é", "-x"])
def test_odd_board_names_are_usage_errors(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    code, out, _ = run(capsys, config(tmp_path), "refresh", "--json", f"--board={name}")
    assert code == 2 and json.loads(out)["error"]["code"] == "invalid_argument"


def test_site_filter_selects_that_sites_boards(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    text = CONFIG.replace("  second:\n", "  second:\n    site: other\n")
    seed_pool(fakebin, sites=["main", "other"])
    cfg = config(tmp_path, text)
    code, body, _ = refresh(capsys, cfg, "--site", "other")
    assert code == 0 and [b["board"] for b in body["boards"]] == ["second"]
    code, out, _ = run(capsys, cfg, "refresh", "--json", "--site", "main", "--board", "second")
    assert code == 10  # not on that site


def test_whoami_runs_once_per_site_and_full_asks_for_refresh(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    refresh(capsys, cfg)
    who = [a for a in fakebin.argvs("ticketctl") if "whoami" in a]
    assert len(who) == 1 and "--refresh" not in who[0]
    assert rows("SELECT site, account_id FROM accounts") == [("main", "acct-me")]
    refresh(capsys, cfg, "--full")
    who = [a for a in fakebin.argvs("ticketctl") if "whoami" in a]
    assert len(who) == 2 and "--refresh" in who[1]


def test_whoami_failure_never_fails_a_board(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin, responses=[{"match": ["whoami"], "exit": 12, "stdout": err("unavailable")}])
    cfg = config(tmp_path)
    code, body, _ = refresh(capsys, cfg)
    assert code == 0 and board(body, "main")["status"] == "ok"
    assert {"code": "me_unknown", "board": "main"} in [
        {k: w[k] for k in ("code", "board")} for w in board(body, "main")["warnings"]
    ]
    validate_against("cli/refresh.json", body)


def test_a_stored_account_survives_a_failed_whoami_with_a_note_not_me_unknown(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    refresh(capsys, cfg)
    seed_pool(fakebin, responses=[{"match": ["whoami"], "exit": 12, "stdout": err("unavailable")}])
    code, body, stderr = refresh(capsys, cfg)
    assert code == 0
    assert all(w["code"] != "me_unknown" for w in board(body, "main")["warnings"])
    assert "whoami" in stderr
    assert rows("SELECT account_id FROM accounts") == [("acct-me",)]


# --- dry run -----------------------------------------------------------------------------------


def test_dry_run_on_a_fresh_state_dir_writes_nothing_not_even_the_directory(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    state = statedir.state_directory()
    assert not state.exists() and not state.parent.exists()
    before = _tree(Path(os.environ["XDG_STATE_HOME"]))
    code, body, _ = refresh(capsys, cfg, "--dry-run")
    assert code == 0 and body["dry_run"] is True
    assert board(body, "main")["counts"]["upserted"] == 2  # the real counts
    assert not state.exists()
    assert _tree(Path(os.environ["XDG_STATE_HOME"])) == before


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")) if root.exists() else []


def test_dry_run_hides_the_stored_failure_when_the_fetch_would_succeed(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    seed_pool(
        fakebin,
        responses=[
            {
                **canned(12, err("rate_limited", retry=90)),
                "match": ["search", "--project=APP"],
                "times": 1,
            }
        ],
    )
    cfg = config(tmp_path)
    assert refresh(capsys, cfg)[0] == 12
    clock.advance(seconds=120)  # the retry window has passed
    before = dump()
    code, body, _ = refresh(capsys, cfg, "--dry-run")
    assert code == 0
    main = board(body, "main")
    assert main["status"] == "ok" and main["fetch"] == "complete"
    assert "error" not in main and "lower_error" not in main and main["retry_after"] is None
    validate_against("cli/refresh.json", body)
    assert dump() == before  # the stored failure row stands


def test_dry_run_on_a_fresh_store_does_not_warn_me_unknown_when_whoami_answers(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    code, body, _ = refresh(capsys, config(tmp_path), "--dry-run")
    assert code == 0
    for name in ("main", "second"):
        assert all(w["code"] != "me_unknown" for w in board(body, name)["warnings"])


def test_dry_run_keeps_me_unknown_when_whoami_fails_and_nothing_is_stored(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin, responses=[{"match": ["whoami"], "exit": 12, "stdout": err("unavailable")}])
    code, body, _ = refresh(capsys, config(tmp_path), "--dry-run")
    assert code == 0
    assert "me_unknown" in [w["code"] for w in board(body, "main")["warnings"]]


def test_dry_run_text_output_is_marked(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    code, out, _ = run(capsys, cfg, "refresh", "--dry-run")
    assert code == 0 and all(line.endswith(" (dry run)") for line in out.splitlines()) and out
    _, real, _ = run(capsys, cfg, "refresh")
    assert "(dry run)" not in real


def test_dry_run_of_a_held_board_reports_the_hold_and_calls_nothing(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    seed_pool(
        fakebin,
        responses=[
            {
                **canned(12, err("rate_limited", retry=90)),
                "match": ["search", "--project=APP"],
                "times": 1,
            }
        ],
    )
    cfg = config(tmp_path)
    refresh(capsys, cfg)
    clock.advance(seconds=30)
    searches = sum(1 for a in fakebin.argvs("ticketctl") if "search" in a)
    before = dump()
    code, body, _ = refresh(capsys, cfg, "--dry-run")
    assert code == 12
    main = board(body, "main")
    assert main["retry_after"] == 60 and main["status"] == "refresh_failed" and "fetch" not in main
    assert main["already_running"] is False and "duration_ms" not in main
    assert (
        sum(1 for a in fakebin.argvs("ticketctl") if "search" in a) == searches + 1
    )  # second only
    assert dump() == before


def test_the_output_duration_is_the_logged_duration(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    code, body, _ = refresh(capsys, config(tmp_path))
    assert code == 0
    logged = {r["board"]: r["duration_ms"] for r in log_records() if r["event"] == "refresh"}
    assert logged and all(board(body, n)["duration_ms"] == d for n, d in logged.items())


def test_dry_run_leaves_a_populated_store_byte_identical(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    seed_pool(fakebin)
    cfg = config(tmp_path)
    refresh(capsys, cfg)
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-1", title="changed", updated="2026-11-29T12:04:00Z"), ticket("BCK-1")],
        account={"account_id": "acct-other", "display_name": "Other"},
    )
    clock.advance(minutes=10)
    before_db = state_db().read_bytes()
    before_dump = dump()
    log_path = state_db().parent / "log.jsonl"
    before_log = log_path.read_bytes()
    code, body, _ = refresh(capsys, cfg, "--dry-run", "--full", "--decision-id", "d1")
    assert code == 0 and body["dry_run"] is True
    assert board(body, "main")["counts"]["upserted"] >= 1
    assert dump() == before_dump
    assert state_db().read_bytes() == before_db
    assert log_path.read_bytes() == before_log
    assert not [
        p for p in state_db().parent.iterdir() if p.name.endswith("-wal") and p.stat().st_size
    ]


def test_dry_run_reports_the_would_be_failure_and_stores_nothing(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin, responses=[canned(12, err("forbidden"))])
    cfg = config(tmp_path)
    code, body, _ = refresh(capsys, cfg, "--dry-run")
    assert code == 12
    assert (
        board(body, "main")["status"] == "refresh_failed"
        and board(body, "main")["fetch"] == "failed"
    )
    assert not statedir.state_directory().exists() and log_records() == []


# --- failures and exit codes -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("canned_error", "status", "error_code"),
    [
        (err("rate_limited", retry=90), "refresh_failed", "lower_failed"),
        (err("auth_required", details={"token_env": "MY_TOKEN"}), "refresh_failed", "lower_failed"),
        (err("invalid_request", "cursor_expired"), "refresh_failed", "lower_failed"),
        (err("invalid_request", "invalid_query"), "disabled", "invalid_argument"),
        (err("forbidden"), "refresh_failed", "lower_failed"),
        (err("unavailable"), "refresh_failed", "lower_failed"),
    ],
)
def test_each_failure_row_exits_12_with_the_normal_output(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    canned_error: dict[str, Any],
    status: str,
    error_code: str,
) -> None:
    seed_pool(
        fakebin, responses=[{**canned(12, canned_error), "match": ["search", "--project=APP"]}]
    )
    cfg = config(tmp_path)
    code, body, _ = refresh(capsys, cfg)
    assert code == 12
    validate_against("cli/refresh.json", body)
    main = board(body, "main")
    assert main["status"] == status and main["fetch"] == "failed"
    assert main["error"]["code"] == error_code
    assert board(body, "second")["status"] == "ok"  # the other boards still refresh
    assert body["complete"] is False
    assert body["errors"][0]["code"] == "partial_results"
    assert body["errors"][0]["details"]["boards"][0]["board"] == "main"
    assert rows("SELECT status FROM boards WHERE name = 'main'") == [(status,)]
    assert [r["event"] for r in log_records()].count("refresh") == 2


def test_a_failed_board_carries_lower_error_into_the_error_details(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(
        fakebin, responses=[{**canned(12, err("forbidden")), "match": ["search", "--project=APP"]}]
    )
    _, body, _ = refresh(capsys, config(tmp_path))
    assert body["errors"][0]["details"]["lower_error"]["code"] == "forbidden"
    assert board(body, "main")["lower_error"]["exit"] == 12


def test_hostile_lower_error_text_never_reaches_the_terminal(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = err("forbidden\x1b[31m", "re\x00ason‮")
    seed_pool(fakebin, responses=[{**canned(12, evil, unchecked=True)}])
    code, out, errtxt = run(capsys, config(tmp_path), "refresh")
    assert code == 12
    assert "\x1b" not in out + errtxt and "‮" not in out + errtxt and "\x00" not in out + errtxt


def test_a_rate_limited_board_is_held_and_reports_seconds_remaining(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    seed_pool(
        fakebin,
        responses=[
            {
                **canned(12, err("rate_limited", retry=90)),
                "match": ["search", "--project=APP"],
                "times": 1,
            }
        ],
    )
    cfg = config(tmp_path)
    _, body, _ = refresh(capsys, cfg)
    assert board(body, "main")["retry_after"] == 90
    searches = sum(1 for a in fakebin.argvs("ticketctl") if "search" in a)
    clock.advance(seconds=30)
    code, body, _ = refresh(capsys, cfg)
    assert code == 12
    main = board(body, "main")
    assert main["retry_after"] == 60 and main["status"] == "refresh_failed" and "fetch" not in main
    assert (
        sum(1 for a in fakebin.argvs("ticketctl") if "search" in a) == searches + 1
    )  # only second
    clock.advance(seconds=61)
    code, body, _ = refresh(capsys, cfg)
    assert (
        code == 0
        and board(body, "main")["status"] == "ok"
        and board(body, "main")["retry_after"] is None
    )


def test_a_truncated_board_exits_12(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    text = CONFIG + "refresh: {max_pages: 1}\n"
    seed_pool(fakebin, page_cap=1)
    code, body, _ = refresh(capsys, config(tmp_path, text), "--board", "main")
    assert code == 12
    assert (
        board(body, "main")["status"] == "truncated" and board(body, "main")["fetch"] == "truncated"
    )
    assert body["complete"] is False


def test_an_excluded_board_never_changes_the_exit_code(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(
        fakebin, responses=[{**canned(12, err("forbidden")), "match": ["search", "--project=APP"]}]
    )
    cfg = config(tmp_path)
    assert refresh(capsys, cfg)[0] == 12
    seed_pool(fakebin)
    code, body, _ = refresh(
        capsys, config(tmp_path, CONFIG.replace("  main:\n", "  main:\n    enabled: false\n"))
    )
    assert code == 0 and [b["board"] for b in body["boards"]] == ["second"]


def test_tool_missing_is_an_exit_12_error_and_releases_the_lease(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    code, out, _ = run(capsys, config(tmp_path), "refresh", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "tool_missing"
    assert rows("SELECT COUNT(*) FROM leases") == [(0,)]


def test_quiet_hides_a_success_but_not_the_exit_12_object(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    code, out, errtxt = run(capsys, cfg, "refresh", "--quiet")
    assert (code, out, errtxt) == (0, "", "")
    seed_pool(
        fakebin, responses=[{**canned(12, err("forbidden")), "match": ["search", "--project=APP"]}]
    )
    code, out, _ = run(capsys, cfg, "refresh", "--quiet", "--json", "--full")
    assert code == 12 and json.loads(out)["boards"]


# --- log record --------------------------------------------------------------------------------


def test_the_refresh_record_carries_decision_ids_and_the_system_actor(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    refresh(
        capsys, config(tmp_path), "--decision-id", "d-1", "--decision-id", "d-2", "--board", "main"
    )
    [rec] = [r for r in log_records() if r["event"] == "refresh"]
    assert rec["decision_ids"] == ["d-1", "d-2"]
    assert (rec["actor"], rec["actor_source"]) == ("auto:ticket-queue", "system")
    assert isinstance(rec["duration_ms"], int)


def test_rerank_flag_with_the_re_rank_off_reports_the_step_skipped(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    code, body, stderr = refresh(capsys, config(tmp_path), "--rerank")
    assert code == 0 and stderr == ""
    assert {(r["board"], r["outcome"], r["reason"]) for r in body["rerank"]} == {
        ("main", "skipped", "rerank_disabled"),
        ("second", "skipped", "rerank_disabled"),
    }


# --- estimate and departures warnings ----------------------------------------------------------


def test_every_ticket_incomplete_on_estimate_warns_estimate_ambiguous(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[
            ticket("APP-1", estimate=None, incomplete=["estimate"]),
            ticket("APP-2", estimate=None, incomplete=["estimate"]),
        ],
    )
    cfg = config(tmp_path)
    _, body, _ = refresh(capsys, cfg, "--board", "main")
    warns = board(body, "main")["warnings"]
    [w] = [w for w in warns if w["code"] == "estimate_ambiguous"]
    assert "fields.estimate" in w["message"] and w["board"] == "main"
    validate_against("cli/refresh.json", body)
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-1", estimate=None, incomplete=["estimate"]), ticket("APP-2")],
    )
    _, body, _ = refresh(capsys, cfg, "--board", "main", "--full")
    assert all(w["code"] != "estimate_ambiguous" for w in board(body, "main")["warnings"])


def test_unchecked_departures_warn(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    seed_pool(fakebin)
    cfg = config(tmp_path)
    refresh(capsys, cfg, "--board", "main")
    clock.advance(minutes=10)
    seed_pool(fakebin, key_errors={"APP-2": {"exit": 12, "code": "forbidden", "reason": None}})
    _, body, _ = refresh(capsys, cfg, "--board", "main")
    assert board(body, "main")["counts"]["departures_unchecked"] == 1
    assert any(w["code"] == "departures_unchecked" for w in board(body, "main")["warnings"])


# --- first selected board per site -------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], {"main": True, "second": False, "third": True}),
        (["--board", "second"], {"second": True}),
        (["--site", "other"], {"third": True}),
    ],
)
def test_unowned_claims_go_to_the_first_selected_board_of_each_site(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected: dict[str, bool],
) -> None:
    text = CONFIG.replace("  off:\n    enabled: false\n    source: {projects: [OFF]}\n", "") + (
        "  third:\n    site: other\n    source: {projects: [THR]}\n"
    )
    seed_pool(fakebin, sites=["main", "other"])
    seen: dict[str, bool] = {}
    real = boardrun.run_board

    def spy(**kw: Any) -> boardrun.BoardRun:
        seen[kw["board"]] = kw["unowned_claims"]
        return real(**kw)

    monkeypatch.setattr(boardrun, "run_board", spy)
    code, _, _ = refresh(capsys, config(tmp_path, text), *argv)
    assert code == 0 and seen == expected


def test_a_disabled_first_board_hands_the_choice_to_the_next(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_pool(fakebin)
    seen: dict[str, bool] = {}
    real = boardrun.run_board

    def spy(**kw: Any) -> boardrun.BoardRun:
        seen[kw["board"]] = kw["unowned_claims"]
        return real(**kw)

    monkeypatch.setattr(boardrun, "run_board", spy)
    refresh(capsys, config(tmp_path, CONFIG.replace("  main:\n", "  main:\n    enabled: false\n")))
    assert seen == {"second": True}


# --- leases and signals ------------------------------------------------------------------------


def test_a_board_whose_lease_is_held_by_a_live_process_is_already_running(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = config(tmp_path)
    with Store.open() as s:
        mine = leases.try_acquire(s, "refresh", "main", heartbeat=False)
    assert mine is not None  # this test process is the live holder
    try:
        code, body, _ = refresh(capsys, cfg)
        assert code == 0
        assert board(body, "main")["already_running"] is True and "fetch" not in board(body, "main")
        assert (
            board(body, "second")["already_running"] is False
            and board(body, "second")["status"] == "ok"
        )
        assert not [a for a in fakebin.argvs("ticketctl") if "search" in a and "APP" in " ".join(a)]
        code, out, _ = run(capsys, cfg, "refresh")
        assert "main already running" in out
        validate_against("cli/refresh.json", body)
    finally:
        mine.release()
    assert rows("SELECT COUNT(*) FROM leases") == [(0,)]


def test_a_held_board_that_was_failing_does_not_make_the_run_exit_12(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(
        fakebin,
        responses=[
            {**canned(12, err("forbidden")), "match": ["search", "--project=APP"], "times": 1}
        ],
    )
    cfg = config(tmp_path)
    assert refresh(capsys, cfg)[0] == 12
    with Store.open() as s:
        mine = leases.try_acquire(s, "refresh", "main", heartbeat=False)
    assert mine is not None
    try:
        code, body, _ = refresh(capsys, cfg)
    finally:
        mine.release()
    assert code == 0 and board(body, "main")["already_running"] is True
    assert board(body, "main")["status"] == "refresh_failed"


def test_an_already_running_board_stays_out_of_the_exit_12_details(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(
        fakebin, responses=[{**canned(12, err("forbidden")), "match": ["search", "--project=BCK"]}]
    )
    cfg = config(tmp_path)
    with Store.open() as s:
        mine = leases.try_acquire(s, "refresh", "main", heartbeat=False)
    assert mine is not None
    try:
        code, body, _ = refresh(capsys, cfg)
    finally:
        mine.release()
    assert code == 12 and board(body, "main")["already_running"] is True
    assert [b["board"] for b in body["errors"][0]["details"]["boards"]] == ["second"]


def _start(cfg: Path, home: Path, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", "--config", str(cfg), "refresh", "--json", *args],
        env={**clean_env(home), "PATH": os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_two_concurrent_refreshes_of_one_board_the_second_says_already_running(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_pool(fakebin, responses=[{"match": ["search"], "gate": True, "times": 1}])
    cfg = config(tmp_path)
    home = Path(os.environ["HOME"])
    first = _start(cfg, home, "--board", "main")
    fakebin.wait_gated("ticketctl")  # the first holds the lease, blocked in its search
    second = _start(cfg, home, "--board", "main")
    try:
        out2, err2 = second.communicate(timeout=60)
    finally:
        fakebin.open_gate("ticketctl")
    assert second.returncode == 0, err2
    assert json.loads(out2)["boards"][0]["already_running"] is True
    first.communicate(timeout=60)
    assert rows("SELECT COUNT(*) FROM leases") == [(0,)]


def test_sigint_mid_refresh_releases_the_lease(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_pool(fakebin, responses=[{"match": ["search"], "gate": True}])
    cfg = config(tmp_path)
    proc = _start(cfg, Path(os.environ["HOME"]), "--board", "main")
    fakebin.wait_gated("ticketctl")
    assert rows("SELECT object FROM leases") == [("refresh:main",)]
    proc.send_signal(signal.SIGINT)  # the exact process this test started
    _, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 130 and "terminated by SIGINT" in stderr
    assert rows("SELECT COUNT(*) FROM leases") == [(0,)]
    assert rows("SELECT COUNT(*) FROM boards") == [(0,)]  # nothing committed


def test_module_exposes_one_clock() -> None:
    assert callable(cmd_refresh._now)
