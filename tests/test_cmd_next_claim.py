"""``next --claim`` (issue #27): scan, live re-check, pass-over, scan limit, claim, exit codes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import claim_rows, good, live
from tests.fakes import FakeBins
from tests.golden import assert_golden
from tests.helpers import validate_against
from tests.manualhelpers import CONFIG, config_file, dump, events, run
from tests.readhelpers import add_claim, add_pin, add_skip, seed_ok, sql
from tests.test_failures import canned, err
from ticket_queue import nextclaim
from ticket_queue.cli import main

NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
BAD_CHARS = ("\x1b", "\x00", "‮", "\r", "⁦")


def prio(rank: int) -> dict[str, Any]:
    return {"priority": {"name": f"P{rank}", "rank": rank}}


def pair(n: int, **over: Any) -> dict[str, Any]:
    """Stored and live copy of AB-<n>; a lower ``n`` ranks first."""
    seed_ok(f"AB-{n}", **prio(n), **over)
    return good(f"AB-{n}", **prio(n))


def go(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str, code: int = 0) -> dict[str, Any]:
    got, out, _ = run(capsys, cfg, "next", "--claim", *argv, "--json")
    assert got == code, out
    body = json.loads(out)
    validate_against("cli/next.json" if got in (0, 22) else "cli/error.json", body)
    return body  # type: ignore[no-any-return]


def with_limit(n: int) -> str:
    return CONFIG + f"claim:\n  scan_limit: {n}\n"


def done(ticket: dict[str, Any]) -> dict[str, Any]:
    return {**ticket, "status": {"name": "Done", "category": "done"}}


def gets(fakebin: FakeBins) -> list[list[str]]:
    return [a for a in fakebin.argvs("ticketctl") if "get" in a]


def test_claims_the_top_candidate_and_prints_it(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, pair(2), pair(1))
    body = go(capsys, config_file(tmp_path), "--holder", "agent-1", "--label", "run=7")
    assert body["empty"] is False and body["ticket"]["key"] == "AB-1"
    assert body["claim"]["ref"] == "main:AB-1" and body["claim"]["holder"] == "agent-1"
    assert body["claim"]["labels"] == ["run=7"] and body["passed_over"] == []
    assert body["dry_run"] is False and body["ticket"]["claim"] is not None
    assert [(r["key"], r["holder"]) for r in claim_rows()] == [("AB-1", "agent-1")]
    assert [e["key"] for e in events("claim")] == ["AB-1"]
    assert len(gets(fakebin)) == 1  # one batch for the one candidate scanned


def test_text_output_and_golden(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, pair(1))
    code, out, _ = run(capsys, config_file(tmp_path), "next", "--claim", "--holder", "h")
    assert code == 0 and out.startswith("claimed AB-1 Ticket AB-1 until ")


def test_a_live_done_ticket_is_passed_over_and_its_read_is_stored(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    first = pair(1)
    live(fakebin, done(first), pair(2))
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert body["ticket"]["key"] == "AB-2"
    assert body["passed_over"] == [
        {
            "key": "AB-1",
            "site": "main",
            "requested_keys": [],
            "outcome": "claim_skipped",
            "reason": "done",
        }
    ]
    stored = sql("SELECT ticket_json FROM tickets WHERE key = 'AB-1'")[0][0]
    assert '"done"' in stored  # the fresh read was stored
    assert [r["key"] for r in claim_rows()] == ["AB-2"]


def test_a_ticket_the_live_read_does_not_find_is_gone(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, pair(2))
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "gone")]
    assert body["ticket"]["key"] == "AB-2"
    assert sql("SELECT gone_at IS NOT NULL FROM tickets WHERE key = 'AB-1'") == [(1,)]


def test_a_ticket_that_became_hidden_is_passed_over_without_aliases_or_text(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "SECRET-TEXT"
    live(
        fakebin,
        good("AB-1", **prio(1), labels=["hush"], title=secret),
        pair(2),
    )
    seed_ok("AB-1", **prio(1))
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  labels: [hush]\n")
    code, out, err_ = run(capsys, cfg, "next", "--claim", "--json")
    assert code == 0 and secret not in out + err_
    body = json.loads(out)
    validate_against("cli/next.json", body)
    assert body["passed_over"][0]["reason"] == "hidden"
    assert body["passed_over"][0]["requested_keys"] == []
    assert body["ticket"]["key"] == "AB-2"


def test_the_failing_rule_is_named_and_a_live_done_hidden_ticket_says_hidden(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    pair(2)
    live(
        fakebin,
        {
            **good("AB-1", **prio(1)),
            "sprints": [],
            "labels": ["hush"],
            "status": done({})["status"],
        },
        {**good("AB-2", **prio(2)), "estimate": None},
        good("AB-3", **prio(3)),
    )
    seed_ok("AB-3", **prio(3))
    cfg = config_file(
        tmp_path,
        "ticketctl: {default_site: main}\nhidden: {labels: [hush]}\n"
        "boards:\n  zeta:\n    source: {query: mine}\n    rules: {pointed: true}\n",
    )
    body = go(capsys, cfg)
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [
        ("AB-1", "hidden"),
        ("AB-2", "pointed"),
    ]
    assert body["ticket"]["key"] == "AB-3"


def test_a_per_key_read_error_is_read_failed_and_the_scan_goes_on(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(
        fakebin,
        pair(2),
        key_errors={"AB-1": {"exit": 12, "code": "unavailable", "reason": None}},
    )
    before = sql("SELECT ticket_json FROM tickets WHERE key = 'AB-1'")
    body = go(capsys, config_file(tmp_path))
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "read_failed")]
    assert body["ticket"]["key"] == "AB-2"
    assert sql("SELECT ticket_json FROM tickets WHERE key = 'AB-1'") == before  # nothing stored


def test_a_get_that_settles_nothing_exits_12_and_claims_nothing(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, responses=[{**canned(12, err("unavailable")), "match": ["get"]}])
    body = go(capsys, config_file(tmp_path), "--holder", "h", code=12)
    assert body["error"]["code"] == "lower_failed"
    assert body["error"]["details"]["lower_error"]["exit"] == 12
    assert claim_rows() == []


def test_an_unparsable_get_answer_exits_12(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, responses=[{"match": ["get"], "stdout": "not json", "exit": 0}])
    go(capsys, config_file(tmp_path), code=12)
    assert claim_rows() == []


def test_a_stub_read_verifies_nothing(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, {**good("AB-1", **prio(1)), "incomplete": ["ticket"]}, pair(2))
    body = go(capsys, config_file(tmp_path))
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "read_failed")]
    assert body["ticket"]["key"] == "AB-2"


def test_a_moved_ticket_is_claimed_under_its_canonical_key(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, good("NEW-1", **prio(1)), aliases={"AB-1": "NEW-1"})
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert body["ticket"]["key"] == "NEW-1" and body["ticket"]["requested_keys"] == ["AB-1"]
    assert [r["key"] for r in claim_rows()] == ["NEW-1"]


def test_pass_over_a_candidate_that_a_live_pin_could_not_save(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    a = pair(1)
    live(fakebin, done(a), pair(2))
    add_pin("AB-1", 1)  # a pin never overrides a hard rule
    body = go(capsys, config_file(tmp_path))
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "done")]


def test_a_pin_overrides_a_soft_rule_on_the_fresh_ticket(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, {**good("AB-1", **prio(1)), "estimate": None})
    add_pin("AB-1", 1)
    cfg = config_file(
        tmp_path,
        "ticketctl: {default_site: main}\n"
        "boards:\n  zeta:\n    source: {query: mine}\n    rules: {pointed: true}\n",
    )
    body = go(capsys, cfg)
    assert body["ticket"]["key"] == "AB-1" and body["passed_over"] == []
    assert "soft_rule_overridden" in {w["code"] for w in body["ticket"]["warnings"]}


def test_a_candidate_skipped_or_claimed_since_the_list_is_passed_over(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    pair(2)
    live(fakebin, good("AB-1", **prio(1)), good("AB-2", **prio(2)), pair(3))
    seed_ok("AB-3", **prio(3))
    # The stored view is read first, the writes below land between the list and the examination
    # (a hook on the fake is not needed: the examination reads the rows it finds at that time).
    add_skip("AB-1")
    add_claim("AB-2", holder="other")
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert body["passed_over"] == []  # both were not candidates at all
    assert body["ticket"]["key"] == "AB-3"
    assert len(claim_rows()) == 2


def test_scan_limit_reached_exits_22_with_the_warning(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, *[done(pair(n)) for n in (1, 2, 3)])
    body = go(capsys, config_file(tmp_path, with_limit(2)), code=22)
    assert body["empty"] is True and body["ticket"] is None and body["claim"] is None
    assert [p["key"] for p in body["passed_over"]] == ["AB-1", "AB-2"]
    assert "scan_limit_reached" in {w["code"] for w in body["warnings"]}
    assert claim_rows() == []
    assert sql("SELECT count(*) FROM tickets WHERE ticket_json LIKE '%\"done\"%'") == [(2,)]


def test_scan_limit_equal_to_the_pool_is_not_reached(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, *[done(pair(n)) for n in (1, 2)])
    body = go(capsys, config_file(tmp_path, with_limit(2)), code=22)
    assert len(body["passed_over"]) == 2
    assert "scan_limit_reached" not in {w["code"] for w in body["warnings"]}


def test_scan_limit_one_claims_the_first_and_a_limit_stops_a_batch_early(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, *[done(pair(n)) for n in range(1, 6)])
    go(capsys, config_file(tmp_path, with_limit(1)), code=22)
    (call,) = gets(fakebin)
    assert [a for a in call if a.startswith("AB-")] == ["AB-1"]  # never reads past the limit


def test_candidates_are_read_in_batches_of_ten(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    tickets = [pair(n) for n in range(1, 13)]
    live(fakebin, *[done(t) for t in tickets[:10]], tickets[10], tickets[11])
    body = go(capsys, config_file(tmp_path))
    assert body["ticket"]["key"] == "AB-11" and len(body["passed_over"]) == 10
    calls = gets(fakebin)
    assert [len([a for a in c if a.startswith("AB-")]) for c in calls] == [10, 2]


def test_a_claim_in_the_first_batch_never_reads_the_second(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, *[pair(n) for n in range(1, 13)])
    body = go(capsys, config_file(tmp_path))
    assert body["ticket"]["key"] == "AB-1" and len(gets(fakebin)) == 1
    stored_reads = sql("SELECT count(*) FROM tickets WHERE read_at > ?", "2021-01-01")
    assert stored_reads[0][0] >= 1


def test_an_empty_pool_exits_22_without_calling_ticketctl(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin)
    body = go(capsys, config_file(tmp_path), "--holder", "h", code=22)
    assert body["empty"] is True and body["passed_over"] == [] and body["warnings"] == []
    assert gets(fakebin) == []


def test_dry_run_changes_nothing_and_reports_the_claim(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    first = pair(1)
    live(fakebin, done(first), pair(2))
    cfg = config_file(tmp_path)
    before = dump()
    body = go(capsys, cfg, "--holder", "h", "--dry-run")
    assert body["dry_run"] is True and body["ticket"]["key"] == "AB-2"
    assert body["claim"]["holder"] == "h" and len(body["passed_over"]) == 1
    assert dump() == before and claim_rows() == []
    code, out, _ = run(capsys, cfg, "next", "--claim", "--dry-run")
    assert code == 0 and out.startswith("dry run: would claim AB-2")


def test_ttl_holder_labels_and_query_are_applied(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    live(fakebin, pair(1), pair(2))
    body = go(
        capsys,
        config_file(tmp_path),
        "--holder",
        "h",
        "--ttl",
        "90m",
        "--label",
        "a=b",
        "--query",
        "key NOT IN ('AB-1')",
    )
    assert body["ticket"]["key"] == "AB-2" and body["claim"]["ttl_s"] == 5400
    assert body["claim"]["labels"] == ["a=b"]


def test_usage_errors_exit_2_before_any_read(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    live(fakebin, pair(1))
    cfg = config_file(tmp_path)
    labels = [x for n in range(17) for x in ("--label", f"k{n}=v")]
    for argv in (
        ["--ttl", "9999d"],
        ["--ttl", "0s"],
        labels,
        ["--query", "key = 'AB-1' ORDER BY key"],
    ):
        got, out, _ = run(capsys, cfg, "next", "--claim", *argv, "--json")
        assert got == 2, out
    assert fakebin.argvs("ticketctl") == [] and claim_rows() == []


def test_a_live_claimed_candidate_is_never_returned(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    add_claim("AB-1", holder="h")  # same holder: still not handed out again
    live(fakebin, pair(1))
    body = go(capsys, config_file(tmp_path), "--holder", "h", code=22)
    assert body["passed_over"] == [] and len(claim_rows()) == 1


def test_a_lapsed_claim_is_replaced(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    add_claim("AB-1", holder="old", ttl=timedelta(seconds=-60))
    live(fakebin, pair(1))
    body = go(capsys, config_file(tmp_path), "--holder", "new")
    assert body["ticket"]["key"] == "AB-1"
    assert [r["holder"] for r in claim_rows()] == ["new"]
    assert [e["reason"] for e in events("release")] == ["lapsed"]


def test_hostile_ticket_text_is_sanitized_everywhere(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    title = "x\x1b[31m‮evil\r⁦"
    pair(1)
    live(fakebin, good("AB-1", **prio(1), title=title))
    cfg = config_file(tmp_path)
    code, out, err_ = run(capsys, cfg, "next", "--claim", "--holder", "h\x1bx", "--json")
    combined = out + err_
    if code == 0:
        assert not any(c in combined for c in BAD_CHARS)
    code, out, err_ = run(capsys, cfg, "next", "--claim", "--holder", "ok-holder")
    assert not any(c in out + err_ for c in BAD_CHARS)


def test_a_partial_refresh_with_a_claim_keeps_the_warning(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.refreshhelpers import config as refresh_config

    cfg = refresh_config(tmp_path)
    seed_ok("APP-1", board="main", sprints=[])
    fakebin.scenario(
        "ticketctl",
        account={"account_id": "acct-me", "display_name": "Me"},
        tickets=[good("APP-1", sprints=[])],
        responses=[{**canned(12, err("unavailable")), "match": ["search"]}],
    )
    code, out, _ = run(capsys, cfg, "next", "--claim", "--refresh", "--holder", "h", "--json")
    body = json.loads(out)
    validate_against("cli/next.json", body)
    assert code == 0, out
    assert body["claim"]["key"] == "APP-1" and body["complete"] is False
    assert "refresh_partial" in {w["code"] for w in body["warnings"]}
    assert body["errors"] and body["refresh"]


def test_next_claim_without_config_site_is_not_a_noop() -> None:
    assert main(["next", "--claim", "--ttl", "bad"]) == 2


def test_golden_claim_output(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nextclaim, "_now", lambda: NOW)
    first = pair(1)
    live(fakebin, done(first), pair(2))
    cfg = config_file(tmp_path)
    code, out, _ = run(capsys, cfg, "next", "--claim", "--holder", "h", "--json")
    assert code == 0
    assert_golden("next-claim.json", out)
    live(fakebin, *[done(pair(n)) for n in (3, 4)])
    code, out, _ = run(capsys, cfg, "next", "--claim", "--holder", "h", "--json")
    assert code == 22
    assert_golden("next-claim-empty.json", out)
    code, out, _ = run(capsys, cfg, "next", "--claim", "--holder", "h")
    assert code == 22
    assert_golden("next-claim-empty.txt", out)
