"""``list`` (issue #23): candidates in order, --all/--skipped/--claimed, queries and limits."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.golden import assert_golden
from tests.manualhelpers import config_file, dump, fails, ok, run, seed
from tests.readhelpers import (
    add_claim,
    add_pin,
    add_skip,
    keys,
    mark_refreshed,
    seed_ok,
    set_account,
    sql,
)
from ticket_queue import statedir


def lst(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return ok(capsys, cfg, "list", *argv, schema="list")


def prio(name: str, rank: int) -> dict[str, Any]:
    return {"priority": {"name": name, "rank": rank}}


def test_an_empty_store_lists_nothing_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = lst(capsys, config_file(tmp_path))
    assert body["tickets"] == [] and body["empty"] is True
    assert (body["count"], body["total"], body["limit"], body["query"]) == (0, 0, 50, None)
    assert body["stale"] is True and body["complete"] is True
    assert body["refreshed_at"] == {"zeta": None, "mid": None}
    assert [b["board"] for b in body["boards"]] == ["zeta", "mid"]  # alpha is excluded


def test_a_first_run_creates_the_store(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lst(capsys, config_file(tmp_path))
    assert (statedir.state_directory() / "state.db").exists()


def test_candidates_come_by_score_with_position_and_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Low", 4))
    seed_ok("AB-2", **prio("Highest", 1))
    seed_ok("AB-3", **prio("Medium", 3))
    body = lst(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-2", "AB-3", "AB-1"]
    assert [t["position"] for t in body["tickets"]] == [1, 2, 3]
    assert all(t["ref"] == f"{t['site']}:{t['key']}" for t in body["tickets"])
    first = body["tickets"][0]
    assert first["board"] == "zeta" and first["eligible"] is True
    assert first["score"] > body["tickets"][1]["score"]
    assert (first["claim"], first["pinned"], first["skipped"], first["rerank"]) == (
        None,
        None,
        None,
        None,
    )
    assert "reasons" not in first and "description" not in first


def test_ties_end_on_created_then_key_numerically(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ("AB-10", "AB-2", "AB-1"):
        seed_ok(key)
    assert keys(lst(capsys, config_file(tmp_path))) == ["AB-1", "AB-2", "AB-10"]


def test_the_default_set_leaves_out_ineligible_tickets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2", status={"name": "Done", "category": "done"})
    body = lst(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-1"] and body["total"] == 1


def test_all_lists_eligible_first_then_ineligible_with_reasons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Low", 4))
    seed_ok("AB-2", status={"name": "Done", "category": "done"}, **prio("Highest", 1))
    seed_ok("AB-3", estimate=None)
    body = lst(capsys, config_file(tmp_path), "--all")
    assert keys(body) == ["AB-1", "AB-2", "AB-3"]
    by = {t["key"]: t for t in body["tickets"]}
    assert by["AB-1"]["position"] == 1 and by["AB-1"]["reasons"] == []
    assert by["AB-2"]["position"] is None and by["AB-2"]["reasons"][0] == "done"
    assert by["AB-3"]["eligible"] is False and "pointed" in by["AB-3"]["reasons"]
    assert by["AB-2"]["verdicts"]["done"] == {
        "result": "fail",
        "reason": "done",
        "overridden_by_pin": False,
    }


def test_limit_counts_after_the_query_and_total_before_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(1, 8):
        seed_ok(f"AB-{n}", title=f"t{n}")
    cfg = config_file(tmp_path)
    body = lst(capsys, cfg, "--limit", "3")
    assert (body["count"], body["total"], body["limit"], body["empty"]) == (3, 7, 3, False)
    assert keys(body) == ["AB-1", "AB-2", "AB-3"]
    q = lst(capsys, cfg, "--query", "key IN ('AB-2','AB-5','AB-6')", "--limit", "2")
    assert (q["count"], q["total"]) == (2, 3)
    assert q["query"] == "key IN ('AB-2','AB-5','AB-6')"


def test_a_big_pool_is_cut_at_the_default_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(1, 61):
        seed_ok(f"AB-{n}")
    cfg = config_file(tmp_path)
    body = lst(capsys, cfg)
    assert (body["count"], body["total"], body["limit"]) == (50, 60, 50)
    assert len(keys(lst(capsys, cfg, "--limit", "1000"))) == 60


@pytest.mark.parametrize("value", ["0", "1001", "-1", "x", "1.5"])
def test_a_bad_limit_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    code, _, _ = run(capsys, config_file(tmp_path), "list", "--limit", value)
    assert code == 2


def test_a_query_filters_and_order_by_sorts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="b", **prio("Highest", 1))
    seed_ok("AB-2", title="a")
    seed_ok("AB-3", title="c")
    cfg = config_file(tmp_path)
    assert keys(lst(capsys, cfg, "--query", "title != 'c'")) == ["AB-1", "AB-2"]
    assert keys(lst(capsys, cfg, "--query", "ORDER BY title")) == ["AB-2", "AB-1", "AB-3"]
    assert keys(lst(capsys, cfg, "--query", "position > 1 ORDER BY key DESC")) == ["AB-3", "AB-2"]


def test_position_in_a_query_is_the_position_before_the_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2")
    body = lst(capsys, config_file(tmp_path), "--query", "key = 'AB-2'")
    assert [t["position"] for t in body["tickets"]] == [2]


def test_order_by_a_field_the_ticket_lacks_sorts_those_last(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", due_date=None)
    seed_ok("AB-2", due_date="2099-01-02")
    seed_ok("AB-3", due_date="2099-01-01")
    cfg = config_file(tmp_path)
    assert keys(lst(capsys, cfg, "--query", "ORDER BY due")) == ["AB-3", "AB-2", "AB-1"]
    assert keys(lst(capsys, cfg, "--query", "ORDER BY due DESC")) == ["AB-2", "AB-3", "AB-1"]


def test_an_explicit_order_by_does_not_force_ineligible_tickets_last(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2", status={"name": "Done", "category": "done"})
    body = lst(capsys, config_file(tmp_path), "--all", "--query", "ORDER BY key DESC")
    assert keys(body) == ["AB-2", "AB-1"]


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("title = ", "bad_query"),
        ("nosuch = 1", "bad_query"),
        ("ORDER BY labels", "bad_query"),
        ("ORDER BY nosuch", "unknown_field"),
        ("title = 'x\x1b[31m'", "bad_query"),
        ("title = 'x‮'", "bad_query"),
        ("x" * 1001, "bad_query"),
    ],
)
def test_a_malformed_query_exits_2_with_the_documented_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], query: str, reason: str
) -> None:
    seed_ok("AB-1")
    body = fails(
        capsys,
        config_file(tmp_path),
        "list",
        "--query",
        query,
        code=2,
        error="invalid_argument",
        reason=reason,
    )
    assert "\x1b" not in str(body) and "‮" not in str(body)


def test_a_query_error_names_the_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = fails(
        capsys,
        config_file(tmp_path),
        "list",
        "--query",
        "title = ",
        code=2,
        error="invalid_argument",
        reason="bad_query",
    )
    assert "position" in body["error"]["details"]


def test_query_and_query_file_together_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    qf = tmp_path / "q.txt"
    qf.write_text("key = 'AB-1'\n", encoding="utf-8")
    code, _, _ = run(capsys, config_file(tmp_path), "list", "--query", "x", "--query-file", str(qf))
    assert code == 2


def test_a_query_file_is_read_and_may_end_in_a_newline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    qf = tmp_path / "q.txt"
    qf.write_text("key = 'AB-2'\n", encoding="utf-8")
    body = lst(capsys, config_file(tmp_path), "--query-file", str(qf))
    assert keys(body) == ["AB-2"]


def test_a_missing_query_file_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run(
        capsys, config_file(tmp_path), "list", "--query-file", str(tmp_path / "nope.txt")
    )
    assert code == 2


def test_an_expensive_query_aborts_and_names_the_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.query import evaluator

    original = evaluator.Budget.__init__
    monkeypatch.setattr(evaluator.Budget, "__init__", lambda self, limit=50: original(self, limit))
    seed_ok("AB-1", title="a" * 500)
    body = fails(
        capsys,
        config_file(tmp_path),
        "list",
        "--query",
        "title LIKE '%a%a%a%b'",
        code=2,
        error="invalid_argument",
        reason="too_expensive",
    )
    assert "AB-1" in body["error"]["message"]


def test_the_default_query_applies_only_with_the_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="keep")
    seed_ok("AB-2", title="drop")
    cfg = config_file(tmp_path, _with_browse("title = 'keep'"))
    assert keys(lst(capsys, cfg)) == ["AB-1", "AB-2"]
    assert keys(lst(capsys, cfg, "--default-query")) == ["AB-1"]
    both = lst(capsys, cfg, "--default-query", "--query", "key = 'AB-2'")
    assert keys(both) == []


def test_an_invalid_default_query_warns_and_is_not_applied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    cfg = config_file(tmp_path, _with_browse("title = "))
    body = lst(capsys, cfg, "--default-query")
    assert keys(body) == ["AB-1"]
    assert [w["code"] for w in body["warnings"]] == ["browse_query_invalid"]


def _with_browse(query: str) -> str:
    from tests.manualhelpers import CONFIG

    return CONFIG + f'browse:\n  query: "{query}"\n'


def test_a_pin_comes_first_in_pin_order_and_overrides_soft_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2")
    seed_ok("AB-3", estimate=None)  # a soft rule fails: only the pin makes it a candidate
    add_pin("AB-3", 1)
    add_pin("AB-2", 2)
    body = lst(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-3", "AB-2", "AB-1"]
    pin = body["tickets"][0]["pinned"]
    assert (pin["pin_position"], pin["blocked"], pin["dormant"]) == (1, False, False)
    assert body["tickets"][0]["verdicts"]["pointed"]["overridden_by_pin"] is True
    assert [w["code"] for w in body["tickets"][0]["warnings"]] == ["soft_rule_overridden"]


def test_a_pinned_ticket_failing_a_hard_rule_is_blocked_and_never_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2", status={"name": "Done", "category": "done"})
    add_pin("AB-2", 1)
    cfg = config_file(tmp_path)
    assert keys(lst(capsys, cfg)) == ["AB-1"]
    body = lst(capsys, cfg, "--all")
    blocked = next(t for t in body["tickets"] if t["key"] == "AB-2")
    assert blocked["pinned"]["blocked"] is True and blocked["position"] is None
    assert "pinned_blocked" in [w["code"] for w in blocked["warnings"]]


def test_an_expired_pin_is_not_pinned(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2")
    add_pin("AB-2", 1, expires=timedelta(seconds=-5))
    body = lst(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-1", "AB-2"] and body["tickets"][1]["pinned"] is None


def test_a_pinned_query_field_matches_live_pins_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    add_pin("AB-2", 1)
    assert keys(lst(capsys, config_file(tmp_path), "--query", "pinned")) == ["AB-2"]


def test_a_dormant_pin_is_not_listed_and_never_pinned_in_a_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-9", board=None)  # in no pool
    add_pin("AB-9", 1)
    cfg = config_file(tmp_path)
    assert keys(lst(capsys, cfg, "--all")) == ["AB-1"]
    assert keys(lst(capsys, cfg, "--query", "pinned")) == []


def test_claimed_lists_live_claims_with_their_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    seed_ok("AB-3")
    add_claim("AB-2", holder="agent-1", labels=["run=7"])
    add_claim("AB-3", ttl=timedelta(seconds=-30))  # lapsed: not live
    cfg = config_file(tmp_path)
    body = lst(capsys, cfg, "--claimed")
    assert keys(body) == ["AB-2"]
    claim = body["tickets"][0]["claim"]
    assert claim["holder"] == "agent-1" and claim["labels"] == ["run=7"]
    assert claim["ref"] == "main:AB-2" and claim["board"] == "zeta"
    assert claim["ticket_state"] == "ok" and claim["expires_in_s"] > 0
    assert body["tickets"][0]["eligible"] is False
    assert body["tickets"][0]["reasons"] == ["claimed"]
    assert keys(lst(capsys, cfg)) == ["AB-1", "AB-3"]


def test_claim_state_reports_done_gone_reassigned_and_moved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_account("me-1")
    seed_ok("AB-1", status={"name": "Done", "category": "done"})
    seed_ok("AB-2", assignee={"account_id": "other", "display_name": "O"})
    seed_ok("AB-3")
    seed_ok("AB-4")
    for k in ("AB-1", "AB-2", "AB-3"):
        add_claim(k)
    add_claim("AB-4", claimed_key="AB-0")
    sql("UPDATE tickets SET gone_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-3'")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'AB-0', 'AB-4')")
    body = lst(capsys, config_file(tmp_path), "--claimed")
    states = {t["key"]: t["claim"]["ticket_state"] for t in body["tickets"]}
    assert states == {"AB-1": "done", "AB-2": "reassigned", "AB-3": "gone", "AB-4": "moved"}


def test_skipped_lists_live_skips_and_sanitizes_the_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    seed_ok("AB-3")
    add_skip("AB-2", reason="why\x1b[31m‮\x00")
    add_skip("AB-3", until=timedelta(seconds=-5))
    cfg = config_file(tmp_path)
    body = lst(capsys, cfg, "--skipped")
    assert keys(body) == ["AB-2"]
    skip = body["tickets"][0]["skipped"]
    assert skip["reason"] == "why<U+001B>[31m<U+202E><U+0000>" and skip["source"] == "human"
    assert body["tickets"][0]["reasons"] == ["skipped"]


def test_claimed_and_skipped_together_are_their_union(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed_ok(k)
    add_claim("AB-1")
    add_skip("AB-3")
    body = lst(capsys, config_file(tmp_path), "--claimed", "--skipped")
    assert sorted(keys(body)) == ["AB-1", "AB-3"]


def test_hostile_ticket_text_is_sanitized_in_json_and_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = "t\x1b[2J‮gnp.exe\x07\x00​\ud800x"
    seed_ok(
        "AB-1",
        title=evil,
        labels=["l\x1b]0;x\x07"],
        epic={"key": "AB-100", "type": "Epic", "title": "e‮"},
    )
    cfg = config_file(tmp_path)
    body = lst(capsys, cfg)
    shown = body["tickets"][0]
    assert shown["title"] == "t<U+001B>[2J<U+202E>gnp.exe<U+0007><U+0000><U+200B><U+D800>x"
    assert shown["labels"] == ["l<U+001B>]0;x<U+0007>"]
    assert shown["epic"]["title"] == "e<U+202E>"
    code, out, _ = run(capsys, cfg, "list")
    assert code == 0
    assert not any(ch in out for ch in "\x1b\x07\x00‮​")
    assert "<U+001B>" in out


def test_a_hidden_ticket_is_never_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.manualhelpers import CONFIG

    seed_ok("AB-1")
    seed_ok("SECRET-1")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    for flags in ([], ["--all"], ["--claimed"], ["--skipped"]):
        assert "SECRET-1" not in keys(lst(capsys, cfg, *flags))
    assert keys(lst(capsys, cfg, "--all")) == ["AB-1"]


def test_board_selects_the_tickets_it_owns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")  # zeta
    seed_ok("AB-2", board="mid")
    seed_ok("AB-3")
    seed_ok("AB-3", board="mid")  # in both: zeta (earlier in config) owns it
    cfg = config_file(tmp_path)
    assert keys(lst(capsys, cfg, "--board", "zeta")) == ["AB-1", "AB-3"]
    mid = lst(capsys, cfg, "--board", "mid")
    assert keys(mid) == ["AB-2"] and [b["board"] for b in mid["boards"]] == ["mid"]
    assert list(mid["refreshed_at"]) == ["mid"]
    assert {t["key"]: t["board"] for t in lst(capsys, cfg)["tickets"]} == {
        "AB-1": "zeta",
        "AB-2": "mid",
        "AB-3": "zeta",
    }


def test_position_is_relative_to_the_selected_boards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2", board="mid")
    cfg = config_file(tmp_path)
    assert [t["position"] for t in lst(capsys, cfg, "--board", "mid")["tickets"]] == [1]
    assert [t["position"] for t in lst(capsys, cfg)["tickets"]] == [1, 2]


def test_board_pinned_tickets_keep_global_pin_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed_ok(k)
    add_pin("AB-3", 1)
    add_pin("AB-1", 3)
    add_pin("AB-2", 2, site="main")
    assert keys(lst(capsys, config_file(tmp_path), "--board", "zeta")) == ["AB-3", "AB-2", "AB-1"]


@pytest.mark.parametrize("board", ["nosuch", "alpha"])
def test_an_unknown_or_excluded_board_exits_10(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], board: str
) -> None:
    body = fails(
        capsys, config_file(tmp_path), "list", "--board", board, code=10, error="not_found"
    )
    if board == "alpha":
        assert "excluded" in body["error"]["message"]


def test_site_selects_the_boards_on_that_site(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    body = lst(capsys, config_file(tmp_path), "--site", "main")
    assert keys(body) == ["AB-1"]
    other = lst(capsys, config_file(tmp_path), "--site", "other")
    assert other["tickets"] == [] and other["boards"] == []


def test_refreshed_at_and_stale_come_from_the_boards_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    at = mark_refreshed("zeta")
    mark_refreshed("mid")
    body = lst(capsys, config_file(tmp_path))
    assert body["refreshed_at"] == {"zeta": at, "mid": at} and body["stale"] is False
    sql("UPDATE boards SET last_refresh_at = '2020-01-01T00:00:00Z' WHERE name = 'mid'")
    assert lst(capsys, config_file(tmp_path))["stale"] is True


def test_a_failed_board_makes_the_output_incomplete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mark_refreshed("zeta")
    sql("UPDATE boards SET status = 'refresh_failed' WHERE name = 'zeta'")
    body = lst(capsys, config_file(tmp_path))
    assert body["complete"] is False


def test_the_rerank_summary_is_per_board_and_inactive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = lst(capsys, config_file(tmp_path))
    assert body["rerank"]["zeta"] == {
        "enabled": False,
        "applied": False,
        "expired": False,
        "made_at": None,
        "age_s": None,
    }


def test_list_never_writes_to_the_store(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    add_pin("AB-1", 1, expires=timedelta(seconds=-5))
    add_skip("AB-1", until=timedelta(seconds=-5))
    add_claim("AB-1", ttl=timedelta(seconds=-5))
    before = dump()
    lst(capsys, config_file(tmp_path), "--all")
    assert dump() == before


def test_one_read_snapshot_serves_the_whole_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh committing while list runs changes nothing already read (one read transaction)."""
    from ticket_queue import readview

    seed_ok("AB-1")
    real = readview.load

    def load_then_commit(*args: Any, **kwargs: Any) -> Any:
        view = real(*args, **kwargs)
        sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'AB-77', 'AB-1')")
        sql("DELETE FROM board_members")
        return view

    monkeypatch.setattr(readview, "load", load_then_commit)
    body = lst(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-1"] and body["tickets"][0]["requested_keys"] == []


def test_text_output_is_one_sanitized_line_per_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="plain")
    seed_ok("AB-2", title="multi\nline")
    code, out, _ = run(capsys, config_file(tmp_path), "list")
    assert code == 0
    lines = out.splitlines()
    assert len(lines) == 2 and "multi<U+000A>line" in lines[1]


def test_text_output_of_an_empty_list_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, config_file(tmp_path), "list")
    assert (code, out) == (0, "no tickets\n")


def test_quiet_suppresses_the_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    code, out, err = run(capsys, config_file(tmp_path), "list", "--quiet")
    assert (code, out, err) == (0, "", "")


def test_goldens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", title="Fix the login", **prio("Highest", 1))
    seed_ok("AB-2", title="Write docs", **prio("Low", 4), labels=["docs"])
    seed_ok("AB-3", title="Done already", status={"name": "Done", "category": "done"})
    add_pin("AB-2", 1)
    add_skip("AB-3", reason="not now")
    seed("ZZ-1", board="mid", title="Other board", sprints=[], created="2020-01-01T00:00:00Z")
    sql("UPDATE pins SET created_at = '2026-11-01T00:00:00Z'")  # the clock is not part of a golden
    sql("UPDATE skips SET created_at = '2026-11-01T00:00:00Z'")
    cfg = config_file(tmp_path)
    code, out, _ = run(capsys, cfg, "list", "--all", "--json")
    assert code == 0
    assert_golden("list-all.json", out)
    code, out, _ = run(capsys, cfg, "list", "--all")
    assert code == 0
    assert_golden("list-all.txt", out)
