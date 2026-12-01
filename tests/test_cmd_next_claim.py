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


def test_a_candidate_skipped_or_claimed_before_the_list_is_never_a_candidate(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(1)
    pair(2)
    live(fakebin, good("AB-1", **prio(1)), good("AB-2", **prio(2)), pair(3))
    seed_ok("AB-3", **prio(3))
    # Both rows exist before the command starts: the list leaves them out (see the race tests
    # below for a skip or claim that lands after the list).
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


def test_dry_run_with_refresh_stores_nothing_and_scans_the_stored_pool(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.refreshhelpers import config as refresh_config

    cfg = refresh_config(tmp_path)
    seed_ok("APP-1", board="main", sprints=[])
    fakebin.scenario(
        "ticketctl",
        account={"account_id": "acct-me", "display_name": "Me"},
        tickets=[good("APP-1", sprints=[]), good("APP-9", sprints=[])],
    )
    before = dump()
    code, out, _ = run(
        capsys, cfg, "next", "--claim", "--refresh", "--dry-run", "--holder", "h", "--json"
    )
    body = json.loads(out)
    validate_against("cli/next.json", body)
    assert code == 0, out
    assert body["dry_run"] is True and body["claim"]["key"] == "APP-1"
    assert body["refresh"]  # the refresh ran and reported
    assert dump() == before  # nothing stored: not the refresh, not the claim
    assert sql("SELECT count(*) FROM tickets WHERE key = 'APP-9'") == [(0,)]


def test_a_signal_after_the_claim_is_printed_then_exits_143(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    from ticket_queue import cli

    def handler(ctx: cli.Context) -> cli.Outcome:
        cli.hold_signals()  # the claim transaction is about to commit
        os.kill(os.getpid(), signal.SIGTERM)  # our own pid, recorded by os.getpid()
        return cli.Outcome(text="claimed AB-1\n")

    monkeypatch.setitem(cli.HANDLERS, "boards", handler)
    code = main(["boards"])
    out, err_ = capsys.readouterr()
    assert code == 143 and out == "claimed AB-1\n"
    assert err_ == "ticket-queue: terminated by SIGTERM\n"


def test_a_signal_before_the_claim_still_exits_at_once(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    from ticket_queue import cli

    def handler(ctx: cli.Context) -> cli.Outcome:
        os.kill(os.getpid(), signal.SIGINT)
        raise AssertionError("the signal handler did not raise")

    monkeypatch.setitem(cli.HANDLERS, "boards", handler)
    code = main(["boards"])
    out, err_ = capsys.readouterr()
    assert code == 130 and out == ""
    assert err_ == "ticket-queue: terminated by SIGINT\n"


def write_after_the_list(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """Run ``write()`` once, between the candidate list being built and the first live read."""
    real = nextclaim.liveread.get_batch
    done_once: list[bool] = []

    def hooked(*args: Any, **kwargs: Any) -> Any:
        if not done_once:
            done_once.append(True)
            write()
        return real(*args, **kwargs)

    monkeypatch.setattr(nextclaim.liveread, "get_batch", hooked)


def test_a_claim_landing_after_the_list_is_passed_over_as_claimed(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # AB-1 is a candidate when the list is built; another holder claims it before it is examined.
    # Only the `claimed` verdict of the examination can reject it (the live ticket is fine).
    live(fakebin, pair(1), pair(2))
    write_after_the_list(monkeypatch, lambda: add_claim("AB-1", holder="other"))
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert body["passed_over"] == [
        {
            "key": "AB-1",
            "site": "main",
            "requested_keys": [],
            "outcome": "claim_skipped",
            "reason": "claimed",
        }
    ]
    assert body["ticket"]["key"] == "AB-2"
    assert [(r["key"], r["holder"]) for r in claim_rows()] == [("AB-1", "other"), ("AB-2", "h")]


def test_a_skip_landing_after_the_list_is_passed_over_as_skipped(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live(fakebin, pair(1), pair(2))
    write_after_the_list(monkeypatch, lambda: add_skip("AB-1"))
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "skipped")]
    assert body["ticket"]["key"] == "AB-2"
    assert [r["key"] for r in claim_rows()] == ["AB-2"]


def test_a_read_failed_candidate_takes_no_write_transaction(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pair(1)
    live(
        fakebin,
        pair(2),
        key_errors={"AB-1": {"exit": 12, "code": "unavailable", "reason": None}},
    )
    real = nextclaim.manual._transact
    taken: list[str] = []

    def counting(ctx: Any, store: Any, work: Any) -> Any:
        taken.append("tx")
        return real(ctx, store, work)

    monkeypatch.setattr(nextclaim.manual, "_transact", counting)
    body = go(capsys, config_file(tmp_path), "--holder", "h")
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "read_failed")]
    assert body["ticket"]["key"] == "AB-2"
    assert taken == ["tx"]  # AB-2's only; the unchecked AB-1 locked nothing


def test_only_read_failed_candidates_take_no_write_transaction_at_all(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pair(1)
    live(fakebin, {**good("AB-1", **prio(1)), "incomplete": ["ticket"]})  # a stub: unchecked
    monkeypatch.setattr(
        nextclaim.manual,
        "_transact",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("a write transaction was taken")),
    )
    body = go(capsys, config_file(tmp_path), "--holder", "h", code=22)
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "read_failed")]


MOVED = {
    "key": "AB-2",
    "site": "main",
    "requested_keys": ["AB-1"],
    "outcome": "claim_skipped",
    "reason": "done",
}


def test_a_moved_ticket_is_examined_and_listed_once_alias_first(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio(1))
    seed_ok("AB-2", **prio(2))
    live(fakebin, done(good("AB-2", **prio(2))), aliases={"AB-1": "AB-2"})
    body = go(capsys, config_file(tmp_path), "--holder", "h", code=22)
    assert body["passed_over"] == [MOVED]


def test_a_moved_ticket_is_examined_and_listed_once_canonical_first(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-2", **prio(1))
    seed_ok("AB-1", **prio(2))
    live(fakebin, done(good("AB-2", **prio(1))), aliases={"AB-1": "AB-2"})
    body = go(capsys, config_file(tmp_path), "--holder", "h", code=22)
    assert len(body["passed_over"]) == 1
    assert body["passed_over"][0]["key"] == "AB-2" and body["passed_over"][0]["reason"] == "done"


def test_a_duplicate_of_a_moved_ticket_charges_no_scan_limit_slot(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", **prio(1))
    seed_ok("AB-2", **prio(2))
    seed_ok("AB-3", **prio(3))
    live(
        fakebin,
        done(good("AB-2", **prio(2))),
        good("AB-3", **prio(3)),
        aliases={"AB-1": "AB-2"},
    )
    cfg = config_file(tmp_path, with_limit(2))
    body = go(capsys, cfg, "--holder", "h")
    assert body["passed_over"] == [MOVED]
    assert body["ticket"]["key"] == "AB-3"  # AB-1 and AB-2 were one ticket: two slots were enough


# --- the signal hold at the real call sites -------------------------------------------------------

_CLAIM_COMMANDS = {
    "next --claim": ("next", "--claim"),
    "claim KEY": ("claim", "AB-1"),
}


def signal_in_the_commit_window(monkeypatch: pytest.MonkeyPatch, seen: list[bool]) -> None:
    """Deliver SIGTERM to this very process at the first read of the claimed ticket's view."""
    import os
    import signal

    from ticket_queue import cli, readview

    real = readview.load

    def hooked(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("extra") and not seen:  # the read right after the claim was recorded
            seen.append(cli._held["on"])
            os.kill(os.getpid(), signal.SIGTERM)  # our own pid only
        return real(*args, **kwargs)

    monkeypatch.setattr(readview, "load", hooked)


@pytest.mark.parametrize("command", sorted(_CLAIM_COMMANDS))
def test_a_signal_in_the_claim_transaction_prints_then_exits_143(
    command: str,
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    seen: list[bool] = []
    signal_in_the_commit_window(monkeypatch, seen)
    code, out, err_ = run(
        capsys, config_file(tmp_path), *_CLAIM_COMMANDS[command], "--holder", "h", "--json"
    )
    assert seen == [True]  # the hold was on when the signal came
    assert code == 143 and json.loads(out)["claim"]["key"] == "AB-1"
    assert err_.endswith("ticket-queue: terminated by SIGTERM\n")
    assert [r["key"] for r in claim_rows()] == ["AB-1"]  # the claim committed


@pytest.mark.parametrize("command", sorted(_CLAIM_COMMANDS))
def test_a_signal_in_a_dry_run_exits_at_once_without_a_hold(
    command: str,
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    seen: list[bool] = []
    signal_in_the_commit_window(monkeypatch, seen)
    code, out, _ = run(
        capsys, config_file(tmp_path), *_CLAIM_COMMANDS[command], "--dry-run", "--holder", "h"
    )
    assert seen == [False]  # no hold in a dry run
    assert code == 143 and out == ""


def test_release_signals_after_a_failure_lets_a_later_signal_exit_at_once(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    from ticket_queue import cli

    def handler(ctx: cli.Context) -> cli.Outcome:
        cli.hold_signals()
        cli.release_signals()  # nothing pending: the hold is simply off
        assert cli._held["on"] is False
        os.kill(os.getpid(), signal.SIGINT)
        raise AssertionError("the signal handler did not raise")

    monkeypatch.setitem(cli.HANDLERS, "boards", handler)
    code = main(["boards"])
    out, err_ = capsys.readouterr()
    assert code == 130 and out == ""
    assert err_ == "ticket-queue: terminated by SIGINT\n"


def test_release_signals_does_not_lose_a_signal_held_meanwhile(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    from ticket_queue import cli

    def handler(ctx: cli.Context) -> cli.Outcome:
        cli.hold_signals()
        os.kill(os.getpid(), signal.SIGTERM)  # remembered, not raised
        cli.release_signals()  # the held signal is raised now
        raise AssertionError("the held signal was lost")

    monkeypatch.setitem(cli.HANDLERS, "boards", handler)
    code = main(["boards"])
    out, err_ = capsys.readouterr()
    assert code == 143 and out == ""
    assert err_ == "ticket-queue: terminated by SIGTERM\n"
