"""``next`` without a claim (issue #24): the top candidate, filters only, exit 22, --refresh."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeBins
from tests.golden import assert_golden
from tests.helpers import validate_against
from tests.manualhelpers import CONFIG, config_file, dump, fails, run
from tests.manualhelpers import ok as _ok
from tests.readhelpers import add_claim, add_pin, add_skip, mark_refreshed, seed_ok, sql
from tests.refreshhelpers import config as refresh_config
from tests.refreshhelpers import seed_pool
from tests.test_failures import canned, err
from ticket_queue import gateway
from ticket_queue.cli import main

BAD_CHARS = ("\x1b", "\x00", "‮", "\r", "⁦")


def nxt(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return _ok(capsys, cfg, "next", *argv, schema="next")


def empty(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    code, out, _ = run(capsys, cfg, "next", *argv, "--json")
    assert code == 22, out
    body = json.loads(out)
    validate_against("cli/next.json", body)
    return body  # type: ignore[no-any-return]


def strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (strings(k) + strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return []


def prio(name: str, rank: int) -> dict[str, Any]:
    return {"priority": {"name": name, "rank": rank}}


def with_browse(query: str) -> str:
    return CONFIG + f'browse:\n  query: "{query}"\n'


def test_next_prints_the_top_candidate_without_claiming(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Low", 4))
    seed_ok("AB-2", **prio("Highest", 1))
    at = mark_refreshed("zeta")
    body = nxt(capsys, config_file(tmp_path))
    assert body["empty"] is False and body["ticket"]["key"] == "AB-2"
    assert body["ticket"]["ref"] == "main:AB-2" and body["ticket"]["position"] == 1
    assert (body["claim"], body["passed_over"], body["refresh"], body["dry_run"]) == (
        None,
        [],
        None,
        False,
    )
    assert body["refreshed_at"] == {"zeta": at, "mid": None} and body["stale"] is True
    assert [b["board"] for b in body["boards"]] == ["zeta", "mid"]
    assert sql("SELECT COUNT(*) FROM claims") == [(0,)]


def test_next_is_the_first_line_of_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for n in range(1, 6):
        seed_ok(f"AB-{n}", **prio("Low", 4 - n % 3))
    seed_ok("AB-9", board="mid")
    cfg = config_file(tmp_path)
    listed = _ok(capsys, cfg, "list", schema="list")["tickets"][0]
    shown = nxt(capsys, cfg)["ticket"]
    assert (shown["key"], shown["score"]) == (listed["key"], listed["score"])


def test_a_live_pin_is_handed_out_first(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2")
    add_pin("AB-2", 1)
    assert nxt(capsys, config_file(tmp_path))["ticket"]["key"] == "AB-2"


def test_dormant_expired_and_blocked_pins_are_never_handed_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-8", board=None, **prio("Highest", 1))
    seed_ok("AB-3", status={"name": "Done", "category": "done"})
    seed_ok("AB-4", **prio("Low", 4))
    add_pin("AB-8", 1)
    add_pin("AB-3", 2)
    add_pin("AB-4", 3, expires=timedelta(seconds=-1))
    assert nxt(capsys, config_file(tmp_path))["ticket"]["key"] == "AB-1"


def test_skipped_claimed_and_done_tickets_are_passed_over(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2", **prio("High", 2))
    seed_ok("AB-3", **prio("Medium", 3))
    seed_ok("AB-4", **prio("Low", 4))
    add_skip("AB-1", reason="x")
    add_claim("AB-2")
    sql(
        "UPDATE tickets SET ticket_json = json_set(ticket_json, '$.status.category', 'done') "
        "WHERE key = 'AB-3'"
    )
    assert nxt(capsys, config_file(tmp_path))["ticket"]["key"] == "AB-4"


def test_a_hidden_candidate_is_never_printed_or_hinted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("SECRET-1", title="the secret plan", **prio("Highest", 1))
    add_pin("SECRET-1", 1)
    seed_ok("AB-1")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    code, out, err = run(capsys, cfg, "next", "--json")
    assert code == 0 and "SECRET" not in out + err and "secret plan" not in out
    assert json.loads(out)["ticket"]["key"] == "AB-1"
    code, out, err = run(capsys, cfg, "next", "--query", "key = 'SECRET-1'", "--json")
    assert code == 22 and json.loads(out)["ticket"] is None
    assert "secret plan" not in out + err


def test_no_candidate_exits_22_with_the_empty_object(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", status={"name": "Done", "category": "done"})
    body = empty(capsys, config_file(tmp_path))
    assert (body["empty"], body["ticket"], body["claim"], body["passed_over"]) == (
        True,
        None,
        None,
        [],
    )
    code, out, _ = run(capsys, config_file(tmp_path), "next")
    assert code == 22 and out.strip() == "no candidate"
    code, out, err = run(capsys, config_file(tmp_path), "next", "--quiet", "--json")
    assert code == 22 and json.loads(out)["empty"] is True and err == ""


def test_an_empty_store_and_a_never_refreshed_board_exit_22_and_are_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = empty(capsys, config_file(tmp_path))
    assert body["stale"] is True and body["refreshed_at"] == {"zeta": None, "mid": None}
    assert body["complete"] is True and body["errors"] == []


def test_a_query_filters_and_the_first_match_wins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="a", **prio("Highest", 1))
    seed_ok("AB-2", title="b")
    seed_ok("AB-3", title="b", **prio("Low", 4))
    cfg = config_file(tmp_path)
    assert nxt(capsys, cfg, "--query", "title = 'b'")["ticket"]["key"] == "AB-2"
    assert nxt(capsys, cfg, "--query", "position > 1")["ticket"]["key"] == "AB-2"
    empty(capsys, cfg, "--query", "title = 'zzz'")


def test_a_query_file_is_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", title="a")
    seed_ok("AB-2", title="b")
    qf = tmp_path / "q.txt"
    qf.write_text("title = 'b'\n", encoding="utf-8")
    assert nxt(capsys, config_file(tmp_path), "--query-file", str(qf))["ticket"]["key"] == "AB-2"


@pytest.mark.parametrize(
    "query",
    ["ORDER BY title", "title = 'a' ORDER BY key DESC", "order by position", "pinned order by key"],
)
def test_order_by_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], query: str
) -> None:
    seed_ok("AB-1")
    body = fails(
        capsys,
        config_file(tmp_path),
        "next",
        "--query",
        query,
        code=2,
        error="invalid_argument",
        reason="order_by_not_allowed",
    )
    assert body["error"]["message"]


def test_order_by_in_a_query_file_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    qf = tmp_path / "q.txt"
    qf.write_text("ORDER BY key", encoding="utf-8")
    fails(
        capsys,
        config_file(tmp_path),
        "next",
        "--query-file",
        str(qf),
        code=2,
        error="invalid_argument",
        reason="order_by_not_allowed",
    )


@pytest.mark.parametrize(
    "query", ["title = ", "nosuch = 1", "title = 'x\x1b[31m'", "title = 'x‮'", "x" * 1001]
)
def test_a_malformed_query_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], query: str
) -> None:
    seed_ok("AB-1")
    code, out, err = run(capsys, config_file(tmp_path), "next", "--query", query, "--json")
    assert code == 2 and json.loads(out)["error"]["reason"] == "bad_query"
    assert "\x1b" not in out + err and "‮" not in out + err


def test_query_and_query_file_together_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    qf = tmp_path / "q.txt"
    qf.write_text("pinned", encoding="utf-8")
    code, _, _ = run(capsys, config_file(tmp_path), "next", "--query", "x", "--query-file", str(qf))
    assert code == 2


def test_the_default_query_applies_only_with_the_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="drop", **prio("Highest", 1))
    seed_ok("AB-2", title="keep")
    cfg = config_file(tmp_path, with_browse("title = 'keep'"))
    assert nxt(capsys, cfg)["ticket"]["key"] == "AB-1"
    assert nxt(capsys, cfg, "--default-query")["ticket"]["key"] == "AB-2"
    empty(capsys, cfg, "--default-query", "--query", "key = 'AB-1'")


def test_an_order_by_in_the_default_query_is_dropped_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="keep", **prio("Highest", 1))
    seed_ok("AB-2", title="keep")
    seed_ok("AB-3", title="drop")
    cfg = config_file(tmp_path, with_browse("title = 'keep' ORDER BY key DESC"))
    body = nxt(capsys, cfg, "--default-query")
    assert body["ticket"]["key"] == "AB-1"  # the ranking, not key DESC
    assert [w["code"] for w in body["warnings"]] == ["browse_query_invalid"]


def test_a_default_query_that_is_only_an_order_by_leaves_no_filter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="keep", **prio("Highest", 1))
    seed_ok("AB-2", title="keep")
    cfg = config_file(tmp_path, with_browse("ORDER BY key DESC"))
    none = empty(capsys, cfg, "--default-query", "--query", "title = 'nosuch'")
    assert none["ticket"] is None  # the user's filter applies: nothing matches
    body = nxt(capsys, cfg, "--default-query", "--query", "title = 'keep'")
    assert body["ticket"]["key"] == "AB-1"  # the ranking, not key DESC
    assert [w["code"] for w in body["warnings"]] == ["browse_query_invalid"]
    plain = nxt(capsys, cfg, "--default-query")
    assert plain["ticket"]["key"] == "AB-1"
    assert [w["code"] for w in plain["warnings"]] == ["browse_query_invalid"]


@pytest.mark.parametrize(
    "query, reason",
    [
        ("ORDER BY bogus", "order_by_not_allowed"),
        ("ORDER BY labels", "order_by_not_allowed"),
        ("ORDER BY key", "order_by_not_allowed"),
        ("title = ORDER BY key", "order_by_not_allowed"),
    ],
)
def test_order_by_is_refused_before_the_rest_is_parsed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], query: str, reason: str
) -> None:
    seed_ok("AB-1")
    fails(
        capsys,
        config_file(tmp_path),
        "next",
        "--query",
        query,
        code=2,
        error="invalid_argument",
        reason=reason,
    )


def test_order_by_inside_a_string_literal_is_allowed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="sort ORDER BY key")
    body = nxt(capsys, config_file(tmp_path), "--query", "title = 'sort ORDER BY key'")
    assert body["ticket"]["key"] == "AB-1"


def test_other_syntax_errors_keep_their_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    fails(
        capsys,
        config_file(tmp_path),
        "next",
        "--query",
        "nosuch = 1",
        code=2,
        error="invalid_argument",
        reason="bad_query",
    )


def test_an_invalid_default_query_warns_and_is_not_applied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    cfg = config_file(tmp_path, with_browse("title = "))
    body = nxt(capsys, cfg, "--default-query")
    assert body["ticket"]["key"] == "AB-1"
    assert [w["code"] for w in body["warnings"]] == ["browse_query_invalid"]


@pytest.mark.parametrize(
    "flag", [["--holder", "h"], ["--ttl", "1h"], ["--label", "a=b"], ["--dry-run"]]
)
def test_claim_options_without_claim_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: list[str]
) -> None:
    seed_ok("AB-1")
    fails(
        capsys,
        config_file(tmp_path),
        "next",
        *flag,
        code=2,
        error="invalid_argument",
        reason="claim_required",
    )


def test_next_claim_is_still_owned_by_issue_27(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    body = fails(capsys, config_file(tmp_path), "next", "--claim", code=12, error="not_implemented")
    assert body["error"]["details"]["issue"] == 27
    assert sql("SELECT COUNT(*) FROM claims") == [(0,)]


def test_board_and_site_select_the_pool(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", **prio("Highest", 1))
    seed_ok("AB-2", board="mid")
    cfg = config_file(tmp_path)
    assert nxt(capsys, cfg, "--board", "mid")["ticket"]["key"] == "AB-2"
    assert nxt(capsys, cfg, "--site", "main")["ticket"]["key"] == "AB-1"
    fails(capsys, cfg, "next", "--board", "nope", code=10, error="not_found")
    fails(capsys, cfg, "next", "--board", "alpha", code=10, error="not_found")


def test_next_never_calls_ticketctl_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def counting(*a: Any, **k: Any) -> Any:
        calls.append(a)
        raise AssertionError("next without --refresh must not call ticketctl")

    monkeypatch.setattr(gateway, "ticketctl", counting)
    seed_ok("AB-1")
    add_pin("AB-1", 1, expires=timedelta(seconds=-1))
    add_claim("AB-1", ttl=timedelta(seconds=-1))
    cfg = config_file(tmp_path)
    before = dump()
    nxt(capsys, cfg)
    empty(capsys, cfg, "--query", "title = 'zzz'")
    assert calls == [] and dump() == before


def test_hostile_text_is_sanitized_in_json_and_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = "a\x1b[31m‮\x00\r⁦b"
    seed_ok("AB-1", title=hostile, labels=[hostile])
    cfg = config_file(tmp_path)
    body = nxt(capsys, cfg)
    assert not any(c in s for s in strings(body) for c in BAD_CHARS)
    code, out, _ = run(capsys, cfg, "next")
    assert code == 0 and not any(c in out for c in BAD_CHARS) and "AB-1" in out


def test_a_concurrent_write_during_the_read_changes_nothing_already_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue import readview

    seed_ok("AB-1")
    add_pin("AB-1", 1)
    real = readview.load

    def load_then_write(*a: Any, **k: Any) -> Any:
        view = real(*a, **k)
        sql("DELETE FROM pins")
        sql("UPDATE tickets SET ticket_json = '{}'")
        return view

    monkeypatch.setattr(readview, "load", load_then_write)
    body = nxt(capsys, config_file(tmp_path))
    assert body["ticket"]["key"] == "AB-1" and body["ticket"]["pinned"] is not None


def test_goldens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", title="Fix the login", **prio("High", 2))
    seed_ok("AB-2", title="Other")
    cfg = config_file(tmp_path)
    code, out, _ = run(capsys, cfg, "next", "--json")
    assert code == 0
    assert_golden("next.json", out)
    code, out, _ = run(capsys, cfg, "next")
    assert code == 0
    assert_golden("next.txt", out)
    code, out, _ = run(capsys, cfg, "next", "--query", "title = 'zzz'", "--json")
    assert code == 22
    assert_golden("next-empty.json", out)


# --- --refresh ---------------------------------------------------------------------------------


def test_refresh_refreshes_only_the_stale_boards(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = refresh_config(tmp_path)
    mark_refreshed("second")  # fresh: left alone
    body = nxt(capsys, cfg, "--refresh")
    assert body["ticket"]["key"] in ("APP-1", "APP-2")
    assert [b["board"] for b in body["refresh"]] == ["main"]
    assert body["refresh"][0]["status"] == "ok" and body["refresh"][0]["mode"] == "full"
    tickets = fakebin.argvs("ticketctl")
    searched = [a for a in tickets if "search" in a]
    assert len(searched) == 1 and "--project=APP" in searched[0]
    verbs = [next(a for a in argv if a in ("whoami", "search", "get")) for argv in tickets]
    assert verbs == ["whoami", "search", "get"]  # one board refreshed, no more
    assert body["refreshed_at"]["main"] is not None and body["stale"] is False
    assert body["warnings"] == [] and body["complete"] is True


def test_refresh_with_ticketctl_missing_is_a_tool_missing_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    cfg = refresh_config(tmp_path)
    monkeypatch.setenv("PATH", str(empty_dir))
    code, out, _ = run(capsys, cfg, "next", "--refresh", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "tool_missing"


def test_refresh_with_nothing_stale_calls_nothing(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = refresh_config(tmp_path)
    mark_refreshed("main")
    mark_refreshed("second")
    seed_ok("APP-1", board="main", sprints=[])
    body = nxt(capsys, cfg, "--refresh")
    assert body["refresh"] == [] and not fakebin.argvs("ticketctl")


def test_refresh_follows_board_selection(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pool(fakebin)
    cfg = refresh_config(tmp_path)
    body = nxt(capsys, cfg, "--refresh", "--board", "second")
    assert [b["board"] for b in body["refresh"]] == ["second"]
    assert body["ticket"]["key"] == "BCK-1"


def test_a_partial_refresh_with_a_candidate_exits_0_with_a_warning(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_config(tmp_path)
    seed_ok("APP-1", board="main", sprints=[])
    fakebin.scenario(
        "ticketctl",
        account={"account_id": "acct-me", "display_name": "Me"},
        responses=[canned(12, err("unavailable"))],
    )
    code, out, _ = run(capsys, cfg, "next", "--refresh", "--json")
    assert code == 0, out
    body = json.loads(out)
    validate_against("cli/next.json", body)
    assert body["ticket"]["key"] == "APP-1" and body["complete"] is False
    assert "refresh_partial" in {w["code"] for w in body["warnings"]}
    assert {b["board"] for b in body["refresh"]} == {"main", "second"}
    assert all(b["status"] != "ok" for b in body["refresh"])
    assert body["errors"] and body["errors"][0]["code"] == "partial_results"


def test_a_failed_refresh_with_no_candidate_exits_22(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_config(tmp_path)
    fakebin.scenario(
        "ticketctl",
        account={"account_id": "acct-me", "display_name": "Me"},
        responses=[canned(12, err("unavailable"))],
    )
    code, out, _ = run(capsys, cfg, "next", "--refresh", "--json")
    body = json.loads(out)
    assert code == 22 and body["empty"] is True
    assert "refresh_partial" in {w["code"] for w in body["warnings"]}


def test_refresh_is_not_called_for_a_dry_run_or_with_claim_options() -> None:
    assert main(["next", "--refresh", "--dry-run"]) == 2
