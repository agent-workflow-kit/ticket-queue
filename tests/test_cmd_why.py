"""``why`` (issue #24): a ticket's signals, verdicts, pin, skip, claim and position, read-only."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.golden import assert_golden
from tests.manualhelpers import CONFIG, config_file, dump, fails, ok, run, seed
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

SIGNALS = ["priority", "sprint", "epic", "due", "assignee", "age", "labels", "size"]
HOSTILE = "a\x1b[31m‮\x00\r⁦b"
BAD_CHARS = ("\x1b", "\x00", "‮", "\r", "⁦")


def why(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return ok(capsys, cfg, "why", *argv, schema="why")


def strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (strings(k) + strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return []


def test_an_eligible_ticket_lists_every_signal_with_its_arithmetic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="Fix it")
    at = mark_refreshed("zeta")
    body = why(capsys, config_file(tmp_path), "AB-1")
    t = body["ticket"]
    assert (t["key"], t["site"], t["ref"], t["title"]) == ("AB-1", "main", "main:AB-1", "Fix it")
    assert (body["board"], body["position"], body["eligible"], body["reasons"]) == (
        "zeta",
        1,
        True,
        [],
    )
    assert [s["signal"] for s in body["signals"]] == SIGNALS
    for s in body["signals"]:
        assert s["shown"] in ("value", "unknown", "none")
        assert s["contribution"] >= 0
    total = sum(s["contribution"] for s in body["signals"])
    assert abs(total - body["deterministic_score"]) < 0.01
    assert body["effective_score"] == body["deterministic_score"]
    assert (body["pin"], body["skip"], body["claim"], body["claim_state"]) == (
        None,
        None,
        None,
        None,
    )
    assert body["failures"] == {"consecutive_failures": 0, "last_failure_at": None}
    assert body["rerank"] is None
    assert body["rerank_summary"]["applied"] is False
    assert body["refreshed_at"] == {"zeta": at} and body["stale"] is False
    assert body["complete"] is True and body["errors"] == [] and body["warnings"] == []


def test_the_score_and_position_agree_with_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", priority={"name": "Low", "rank": 4})
    seed_ok("AB-2", priority={"name": "Highest", "rank": 1})
    cfg = config_file(tmp_path)
    for t in ok(capsys, cfg, "list", schema="list")["tickets"]:
        body = why(capsys, cfg, t["key"])
        assert (body["position"], body["effective_score"]) == (t["position"], t["score"])


def test_an_ineligible_ticket_has_reasons_and_no_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", status={"name": "Done", "category": "done"})
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert (body["eligible"], body["position"], body["reasons"][0]) == (False, None, "done")
    assert body["verdicts"]["done"]["result"] == "fail"


def test_a_pin_overrides_soft_rules_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed("AB-1", sprints=[])
    add_pin("AB-1", 1)
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["pin"]["pin_position"] == 1 and body["pin"]["dormant"] is False
    assert body["eligible"] is True and body["position"] == 1 and body["reasons"] == []
    assert [(w["code"], w.get("rule")) for w in body["warnings"]] == [
        ("soft_rule_overridden", "sprint")
    ]


def test_a_pin_blocked_by_a_hard_rule_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", status={"name": "Done", "category": "done"})
    add_pin("AB-1", 1)
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["pin"]["blocked"] is True and body["position"] is None
    assert "pinned_blocked" in {w["code"] for w in body["warnings"]}


def test_a_dormant_pin_is_shown_as_dormant_and_the_ticket_has_no_pool_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-9", board=None)
    add_pin("AB-9", 1)
    body = why(capsys, config_file(tmp_path), "AB-9")
    assert body["pin"]["dormant"] is True and body["pin"]["pin_position"] == 1
    assert (body["board"], body["position"]) == (None, None)
    assert (body["deterministic_score"], body["effective_score"]) == (None, None)
    assert body["rerank_summary"] is None
    assert [s["signal"] for s in body["signals"]] == SIGNALS


def test_an_expired_pin_and_claim_are_not_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_pin("AB-1", 1, expires=timedelta(seconds=-1))
    add_claim("AB-1", ttl=timedelta(seconds=-1))
    add_skip("AB-1", until=timedelta(seconds=-1))
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert (body["pin"], body["claim"], body["claim_state"], body["skip"]) == (
        None,
        None,
        None,
        None,
    )
    assert body["eligible"] is True


def test_a_skip_is_reported_with_a_sanitized_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_skip("AB-1", reason=HOSTILE)
    cfg = config_file(tmp_path)
    body = why(capsys, cfg, "AB-1")
    assert body["skip"]["source"] == "human" and body["eligible"] is False
    assert body["reasons"] == ["skipped"]
    assert not any(c in s for s in strings(body) for c in BAD_CHARS)
    _, out, _ = run(capsys, cfg, "why", "AB-1")
    assert not any(c in out for c in BAD_CHARS)


def test_a_claim_reports_its_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", assignee={"account_id": "other-1", "display_name": "Other"})
    set_account("me-1")
    add_claim("AB-1", labels=["a=b"])
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["claim"]["holder"] == "agent-1" and body["claim"]["labels"] == ["a=b"]
    assert body["claim_state"] == body["claim"]["ticket_state"] == "reassigned"
    assert "reassigned" in {w["code"] for w in body["warnings"]}
    assert body["eligible"] is False and body["reasons"][0] == "claimed"


def test_a_claim_on_a_done_ticket_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", status={"name": "Done", "category": "done"})
    add_claim("AB-1")
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["claim_state"] == "done"
    assert "ticket_done" in {w["code"] for w in body["warnings"]}


def test_failures_are_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    sql(
        "INSERT INTO ticket_state(site, key, consecutive_failures, last_failure_at) "
        "VALUES ('main', 'AB-1', 2, '2026-11-01T00:00:00Z')"
    )
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["failures"] == {
        "consecutive_failures": 2,
        "last_failure_at": "2026-11-01T00:00:00Z",
    }


def test_the_key_is_taken_in_any_case_with_a_site_or_an_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-9', 'AB-1')")
    cfg = config_file(tmp_path)
    for arg in ("ab-1", "main:AB-1", "OLD-9"):
        t = why(capsys, cfg, arg)["ticket"]
        assert t["key"] == "AB-1" and t["requested_keys"] in ([], ["OLD-9"])


def test_a_key_on_several_sites_is_ambiguous_unless_a_site_is_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-1", site="other", board=None)
    cfg = config_file(tmp_path)
    body = fails(capsys, cfg, "why", "AB-1", code=21, error="ambiguous_key")
    assert body["error"]["details"]["candidates"] == [
        {"site": "main", "key": "AB-1"},
        {"site": "other", "key": "AB-1"},
    ]
    assert why(capsys, cfg, "other:AB-1")["ticket"]["site"] == "other"
    assert why(capsys, cfg, "AB-1", "--site", "main")["ticket"]["site"] == "main"


def test_a_key_in_no_store_is_not_found_with_the_boards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = fails(capsys, config_file(tmp_path), "why", "AB-1", code=10, error="not_found")
    assert [b["board"] for b in body["error"]["details"]["boards"]] == ["zeta", "alpha", "mid"]
    assert "no pool" in body["error"]["message"]


def test_a_hidden_ticket_is_refused_and_never_described(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("SECRET-1", title="the secret plan", labels=["classified"])
    add_pin("SECRET-1", 1)
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    code, out, err = run(capsys, cfg, "why", "SECRET-1", "--json")
    assert code == 20
    body = json.loads(out)
    assert (body["error"]["code"], body["error"]["reason"]) == ("refused", "hidden")
    assert "secret plan" not in out + err and "classified" not in out + err


def test_a_tombstone_is_refused_as_hidden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    sql(
        "UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z', ticket_json = "
        '\'{"site":"main","key":"AB-1"}\''
    )
    fails(capsys, config_file(tmp_path), "why", "AB-1", code=20, error="refused", reason="hidden")


def test_a_hidden_ticket_on_another_site_does_not_make_the_key_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("SECRET-1")
    seed_ok("SECRET-1", site="other", board=None)
    sql(
        "UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z', ticket_json = "
        '\'{"site":"main","key":"SECRET-1"}\' WHERE site = \'main\''
    )
    body = why(capsys, config_file(tmp_path), "SECRET-1")
    assert body["ticket"]["site"] == "other"


def test_the_same_key_visible_on_two_sites_is_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("SECRET-1")
    seed_ok("SECRET-1", site="other", board=None)
    fails(capsys, config_file(tmp_path), "why", "SECRET-1", code=21, error="ambiguous_key")


def test_a_hidden_refusal_echoes_only_the_key_typed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("SECRET-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-5', 'SECRET-1')")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    code, out, err = run(capsys, cfg, "why", "OLD-5", "--json")
    assert code == 20
    body = json.loads(out)
    assert body["error"]["details"]["key"] == "OLD-5"
    assert "SECRET-1" not in out + err


def test_why_never_calls_ticketctl_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def counting(*a: Any, **k: Any) -> Any:
        calls.append(a)
        raise AssertionError("why must not call ticketctl")

    monkeypatch.setattr(gateway, "ticketctl", counting)
    seed_ok("AB-1")
    add_pin("AB-1", 1, expires=timedelta(seconds=-1))
    add_claim("AB-1", ttl=timedelta(seconds=-1))
    cfg = config_file(tmp_path)
    before = dump()
    why(capsys, cfg, "AB-1")
    fails(capsys, cfg, "why", "AB-2", code=10, error="not_found")
    assert calls == [] and dump() == before


def test_hostile_ticket_text_is_sanitized_in_every_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok(
        "AB-1",
        title=HOSTILE,
        labels=[HOSTILE, "x"],
        priority={"name": HOSTILE, "rank": 3},
        status={"name": HOSTILE, "category": "new"},
        assignee={"account_id": HOSTILE, "display_name": HOSTILE},
        parent={"key": "AB-5", "title": HOSTILE},
        epic={"key": "AB-6", "title": HOSTILE},
        sprints=[{"id": 1, "name": HOSTILE, "state": "active", "start": None, "end": None}],
    )
    add_skip("AB-1", reason=HOSTILE)
    cfg = config_file(tmp_path)
    body = why(capsys, cfg, "AB-1")
    assert not any(c in s for s in strings(body) for c in BAD_CHARS)
    code, out, _ = run(capsys, cfg, "why", "AB-1")
    assert code == 0 and not any(c in out for c in BAD_CHARS)


def test_a_raw_signal_value_is_cut_to_200_characters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", priority={"name": "P" * 5000, "rank": 3})
    body = why(capsys, config_file(tmp_path), "AB-1")
    raws = [s["raw"] for s in body["signals"] if isinstance(s["raw"], str)]
    assert raws and all(len(r) <= 200 for r in raws)


@pytest.mark.parametrize("arg", ["nope", "AB-1;x", "a:b:c-1", "AB-1\x1b[31m", ""])
def test_a_bad_key_exits_2_without_echoing_controls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arg: str
) -> None:
    code, out, err = run(capsys, config_file(tmp_path), "why", arg)
    assert code == 2 and "\x1b" not in out + err


def test_a_concurrent_refresh_during_the_read_changes_nothing_already_read(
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
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["pin"] is not None and body["ticket"]["key"] == "AB-1"


def test_an_unrefreshed_board_is_stale_and_complete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    body = why(capsys, config_file(tmp_path), "AB-1")
    assert body["refreshed_at"] == {"zeta": None} and body["stale"] is True
    assert body["complete"] is True


def test_goldens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1", title="Fix the login", priority={"name": "High", "rank": 2})
    seed_ok("AB-2", title="Already done", status={"name": "Done", "category": "done"})
    seed("AB-3", title="Pinned without sprint", sprints=[], created="2020-01-01T00:00:00Z")
    add_pin("AB-3", 1)
    sql("UPDATE pins SET created_at = '2026-11-01T00:00:00Z'")
    seed_ok("SECRET-1", title="hidden one")
    cfg = config_file(tmp_path, CONFIG + "hidden:\n  projects: [SECRET]\n")
    for name, key in (
        ("why-eligible", "AB-1"),
        ("why-ineligible", "AB-2"),
        ("why-pinned", "AB-3"),
    ):
        code, out, _ = run(capsys, cfg, "why", key, "--json")
        assert code == 0
        assert_golden(f"{name}.json", out)
        code, out, _ = run(capsys, cfg, "why", key)
        assert code == 0
        assert_golden(f"{name}.txt", out)
    code, out, _ = run(capsys, cfg, "why", "SECRET-1", "--json")
    assert code == 20
    assert_golden("why-hidden.json", out)
