"""``show`` (issue #23): one stored ticket with description, verdicts and state."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.golden import assert_golden
from tests.manualhelpers import CONFIG, config_file, fails, ok, run, seed
from tests.readhelpers import (
    add_claim,
    add_pin,
    add_skip,
    mark_refreshed,
    seed_ok,
    set_account,
    sql,
)
from ticket_queue import gateway


def show(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return ok(capsys, cfg, "show", *argv, schema="show")


def test_show_prints_the_ticket_with_description_verdicts_and_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="Fix it", description="line one\nline two")
    at = mark_refreshed("zeta")
    body = show(capsys, config_file(tmp_path), "AB-1")
    t = body["ticket"]
    assert (t["key"], t["site"], t["ref"], t["title"]) == ("AB-1", "main", "main:AB-1", "Fix it")
    assert t["description"] == "line one\nline two"
    assert t["description_read_at"] is not None
    assert (t["board"], t["position"], t["eligible"]) == ("zeta", 1, True)
    assert t["verdicts"]["done"]["result"] == "pass"
    assert (t["claim"], t["pinned"], t["skipped"]) == (None, None, None)
    assert body["refreshed_at"] == {"zeta": at} and body["stale"] is False
    assert "degraded" not in t


def test_a_ticket_without_a_read_description_has_nulls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    t = show(capsys, config_file(tmp_path), "AB-1")["ticket"]
    assert t["description"] is None and t["description_read_at"] is None


def test_the_key_is_taken_in_any_case_with_a_site_or_an_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-9', 'AB-1')")
    cfg = config_file(tmp_path)
    for arg in ("ab-1", "main:AB-1", "OLD-9", "main:old-9"):
        t = show(capsys, cfg, arg)["ticket"]
        assert t["key"] == "AB-1" and t["requested_keys"] == ["OLD-9"]
    code, _, _ = run(capsys, cfg, "show", "AB-1", "--site", "main")
    assert code == 0


def test_a_key_on_several_sites_is_ambiguous_unless_a_site_is_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-1", site="other", board=None)
    cfg = config_file(tmp_path)
    body = fails(capsys, cfg, "show", "AB-1", code=21, error="ambiguous_key")
    assert body["error"]["details"]["candidates"] == [
        {"site": "main", "key": "AB-1"},
        {"site": "other", "key": "AB-1"},
    ]
    assert show(capsys, cfg, "other:AB-1")["ticket"]["site"] == "other"
    assert show(capsys, cfg, "AB-1", "--site", "main")["ticket"]["site"] == "main"


def test_a_key_in_no_store_is_not_found_with_the_boards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = fails(capsys, config_file(tmp_path), "show", "AB-1", code=10, error="not_found")
    boards = body["error"]["details"]["boards"]
    assert [b["board"] for b in boards] == ["zeta", "alpha", "mid"]
    assert boards[0]["site"] == "main" and "source" in boards[0]
    assert "no pool" in body["error"]["message"]


def test_show_never_reads_live(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("show must not call ticketctl")

    monkeypatch.setattr(gateway, "ticketctl", boom)
    seed_ok("AB-1")
    cfg = config_file(tmp_path)
    show(capsys, cfg, "AB-1")
    fails(capsys, cfg, "show", "AB-2", code=10, error="not_found")


def test_a_ticket_in_no_pool_has_no_board_score_or_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-9", board=None)
    t = show(capsys, config_file(tmp_path), "AB-9")["ticket"]
    assert (t["board"], t["score"], t["position"]) == (None, None, None)
    assert t["verdicts"]["status"]["result"] == "pass"  # the built-in default rules


def test_position_agrees_with_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", priority={"name": "Low", "rank": 4})
    seed_ok("AB-2", priority={"name": "Highest", "rank": 1})
    seed_ok("AB-3", board="mid")
    cfg = config_file(tmp_path)
    listed = ok(capsys, cfg, "list", schema="list")
    for t in listed["tickets"]:
        shown = show(capsys, cfg, t["key"])["ticket"]
        assert (shown["position"], shown["score"]) == (t["position"], t["score"])


def test_a_hidden_ticket_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("SECRET-1")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    body = fails(capsys, cfg, "show", "SECRET-1", code=20, error="refused", reason="hidden")
    assert "SECRET-1" in body["error"]["message"] or body["error"]["message"]


def test_a_hidden_refusal_echoes_only_the_key_typed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("SECRET-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-5', 'SECRET-1')")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    code, out, err = run(capsys, cfg, "show", "OLD-5", "--json")
    assert code == 20
    assert json.loads(out)["error"]["details"]["key"] == "OLD-5"
    assert "SECRET-1" not in out + err


def test_a_tombstone_is_refused_as_hidden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    sql(
        "UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z', ticket_json = "
        '\'{"site":"main","key":"AB-1"}\''
    )
    fails(capsys, config_file(tmp_path), "show", "AB-1", code=20, error="refused", reason="hidden")


def test_a_degraded_stub_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    sql("UPDATE tickets SET degraded = 1")
    assert show(capsys, config_file(tmp_path), "AB-1")["ticket"]["degraded"] is True


def test_a_dormant_pin_shows_as_pinned_with_state_dormant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-9", board=None)
    add_pin("AB-9", 1)
    t = show(capsys, config_file(tmp_path), "AB-9")["ticket"]
    assert t["pinned"]["dormant"] is True and t["pinned"]["pin_position"] == 1
    assert t["position"] is None


def test_a_live_pin_claim_and_skip_are_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_pin("AB-1", 1)
    add_claim("AB-1", labels=["a=b"])
    add_skip("AB-1", reason="later")
    t = show(capsys, config_file(tmp_path), "AB-1")["ticket"]
    assert t["pinned"]["blocked"] is True  # claimed and skipped: hard rules
    assert t["claim"]["labels"] == ["a=b"] and t["skipped"]["reason"] == "later"
    assert t["eligible"] is False and t["position"] is None
    assert "pinned_blocked" in {w["code"] for w in t["warnings"]}


def test_an_expired_claim_and_pin_are_not_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", ttl=timedelta(seconds=-1))
    add_pin("AB-1", 1, expires=timedelta(seconds=-1))
    t = show(capsys, config_file(tmp_path), "AB-1")["ticket"]
    assert (t["claim"], t["pinned"], t["eligible"]) == (None, None, True)


def test_the_account_decides_the_assignee_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", assignee={"account_id": "me-1", "display_name": "Me"})
    cfg = config_file(tmp_path)
    assert show(capsys, cfg, "AB-1")["ticket"]["verdicts"]["assignee"]["result"] == "unknown"
    set_account("me-1")
    assert show(capsys, cfg, "AB-1")["ticket"]["verdicts"]["assignee"]["result"] == "pass"


def test_hostile_text_is_sanitized_everywhere(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="a\x1b[31m‮", description="d\x1b[0m\nok\x00‮\r")
    cfg = config_file(tmp_path)
    t = show(capsys, cfg, "AB-1")["ticket"]
    assert t["title"] == "a<U+001B>[31m<U+202E>"
    assert t["description"] == "d<U+001B>[0m\nok<U+0000><U+202E><U+000D>"
    code, out, _ = run(capsys, cfg, "show", "AB-1")
    assert code == 0 and not any(ch in out for ch in "\x1b\x00‮\r")
    assert "ok" in out


def test_show_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tests.manualhelpers import dump

    seed_ok("AB-1")
    add_pin("AB-1", 1, expires=timedelta(seconds=-1))
    before = dump()
    show(capsys, config_file(tmp_path), "AB-1")
    assert dump() == before


def test_a_bad_key_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for arg in ("nope", "AB-1;x", "a:b:c-1"):
        code, _, _ = run(capsys, config_file(tmp_path), "show", arg)
        assert code == 2


def test_goldens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", title="Fix the login", description="Steps:\n1. open\n2. fail")
    seed("ZZ-1", board=None, title="Orphan", sprints=[])
    sql("UPDATE tickets SET description_read_at = '2026-11-01T00:00:00Z'")
    cfg = config_file(tmp_path)
    for name, key in (("show", "AB-1"), ("show-nopool", "ZZ-1")):
        code, out, _ = run(capsys, cfg, "show", key, "--json")
        assert code == 0
        assert_golden(f"{name}.json", out)
    code, out, _ = run(capsys, cfg, "show", "AB-1")
    assert code == 0
    assert_golden("show.txt", out)
