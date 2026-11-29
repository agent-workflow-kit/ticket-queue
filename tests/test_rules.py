"""Eligibility rules: one verdict per rule (pass, fail, unknown), reasons, pins and live state."""
# ruff: noqa: E501

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from ticket_queue import model, rules, ticketstore
from ticket_queue.config_model import Rules
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.rules import RuleInputs, StoreFacts, evaluate, is_live

from .fakes import ticket
from .helpers import _registry

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
ME = "acct-me"
ACTIVE = {"id": 1, "name": "S1", "state": "active", "start": None, "end": None}
FUTURE = {"id": 2, "name": "S2", "state": "future", "start": None, "end": None}
CLOSED = {"id": 3, "name": "S0", "state": "closed", "start": None, "end": None}


def stored(key: str = "AB-1", *, drop: tuple[str, ...] = (), **over: Any) -> model.StoredTicket:
    raw = ticket(key, **{"sprints": [ACTIVE], **over})
    for name in drop:
        del raw[name]
    fields = json.loads(ticketstore.canonicalize(raw).json())
    return model.StoredTicket(
        site="main",
        key=key,
        fields=fields,
        description=None,
        description_read_at=None,
        degraded=False,
        read_at="2026-11-29T10:00:00Z",
        gone_at=None,
        hidden_at=None,
        state_since=None,
        first_seen="2026-11-01T00:00:00Z",
        last_seen="2026-11-29T10:00:00Z",
        updated_remote=None,
    )


def inputs(**over: Any) -> RuleInputs:
    return replace(RuleInputs.default(HiddenRules(), ME), **over)


def run(t: model.StoredTicket, ri: RuleInputs | None = None, **facts: Any) -> rules.Eligibility:
    return evaluate(t, ri or inputs(), StoreFacts(**facts))


def test_a_plain_ticket_passes_every_rule_and_is_eligible() -> None:
    e = run(stored())
    assert list(e.verdicts) == list(rules.RULES)
    assert all(v.result == "pass" and v.reason is None for v in e.verdicts.values())
    assert e.eligible and e.reason is None and not e.pinned_blocked


def test_rule_order_and_kinds_match_the_interface_table() -> None:
    assert rules.RULES == (
        "done", "gone", "hidden", "claimed", "skipped",
        "status", "pointed", "sprint", "unblocked", "assignee", "parent",
    )  # fmt: skip
    assert rules.HARD == frozenset({"done", "gone", "hidden", "claimed", "skipped"})


def test_verdict_names_and_reasons_validate_against_the_schema() -> None:
    e = run(stored(estimate=None), claimed=True)
    schema = {"$ref": "ticket-queue/defs.json#/$defs/verdicts"}
    Draft202012Validator(schema, registry=_registry()).validate(e.to_json())
    assert set(e.to_json()) == set(rules.RULES)


# -- hard rules ------------------------------------------------------------------------------


def test_done() -> None:
    e = run(stored(status={"name": "Done", "category": "done"}))
    assert e.verdicts["done"].result == "fail" and e.reason == "done"
    assert not e.eligible


def test_gone() -> None:
    e = run(replace(stored(), gone_at="2026-11-29T11:00:00Z"))
    assert e.verdicts["gone"].result == "fail" and e.reason == "gone"


def test_hidden_by_project_label_and_tombstone() -> None:
    ri = inputs(hidden=HiddenRules(projects=["sec*"], labels=["Conf?"]))
    assert run(stored("SECX-1"), ri).reason == "hidden"
    assert run(stored(labels=["confi"]), ri).reason == "hidden"
    assert run(stored(labels=["other"]), ri).eligible
    tomb = replace(
        stored(), fields={"site": "main", "key": "AB-1"}, hidden_at="2026-11-29T09:00:00Z"
    )
    e = run(tomb)
    assert e.verdicts["hidden"].result == "fail" and e.reason == "hidden"


def test_hidden_fails_closed_when_labels_are_unreadable_and_label_patterns_exist() -> None:
    ri = inputs(hidden=HiddenRules(labels=["x"]))
    assert run(stored(drop=("labels",)), ri).reason == "hidden"
    assert run(stored(drop=("labels",)), inputs()).eligible  # no label patterns: nothing to match


def test_claimed_and_skipped_come_from_facts() -> None:
    assert run(stored(), claimed=True).reason == "claimed"
    assert run(stored(), skipped=True).reason == "skipped"
    assert run(stored()).eligible


def test_is_live_at_now() -> None:
    iso = lambda d: (NOW + d).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    assert is_live(iso(timedelta(seconds=1)), NOW)
    assert not is_live(iso(timedelta(0)), NOW)  # ends at the instant
    assert not is_live(iso(-timedelta(seconds=1)), NOW)
    assert is_live(None, NOW)  # no end: live until removed
    assert is_live("garbage", NOW)  # unreadable: fail closed (stays live)


# -- soft rules: pass / fail / unknown ------------------------------------------------------


@pytest.mark.parametrize(
    ("category", "setting", "result"),
    [
        ("new", ["new"], "pass"),
        ("indeterminate", ["new"], "fail"),
        ("indeterminate", ["new", "indeterminate"], "pass"),
        ("done", ["new"], "fail"),
        ("indeterminate", False, "pass"),
    ],
)
def test_status(category: str, setting: Any, result: str) -> None:
    t = stored(status={"name": "S", "category": category})
    ri = inputs(rules=Rules(status_category=setting))
    v = run(t, ri).verdicts["status"]
    assert v.result == result and v.reason == (None if result == "pass" else "status")


def test_status_not_read_fails_closed_without_an_unknown_reason() -> None:
    v = run(stored(drop=("status",))).verdicts["status"]
    assert (v.result, v.reason) == ("fail", "status")
    v = run(stored(incomplete=["status"])).verdicts["status"]
    assert (v.result, v.reason) == ("fail", "status")


def test_pointed() -> None:
    assert run(stored(estimate=0)).verdicts["pointed"].result == "pass"
    assert run(stored(estimate=None)).verdicts["pointed"].reason == "pointed"
    v = run(stored(estimate=5, incomplete=["estimate"])).verdicts["pointed"]
    assert (v.result, v.reason) == ("unknown", "estimate_unknown")
    v = run(stored(drop=("estimate",))).verdicts["pointed"]
    assert (v.result, v.reason) == ("unknown", "estimate_unknown")
    off = inputs(rules=Rules(pointed=False))
    assert run(stored(estimate=None), off).verdicts["pointed"].result == "pass"


@pytest.mark.parametrize(
    ("setting", "sprints", "result"),
    [
        ("open", [ACTIVE], "pass"),
        ("open", [FUTURE], "fail"),
        ("open", [CLOSED], "fail"),
        ("open", [], "fail"),
        ("open_or_future", [FUTURE], "pass"),
        ("open_or_future", [CLOSED], "fail"),
        ("any", [], "pass"),
        (False, [], "pass"),
        ("open", None, "unknown"),
        ("open_or_future", None, "unknown"),
    ],
)
def test_sprint(setting: Any, sprints: Any, result: str) -> None:
    v = run(stored(sprints=sprints), inputs(rules=Rules(sprint=setting))).verdicts["sprint"]
    assert v.result == result
    assert v.reason == {"pass": None, "fail": "sprint", "unknown": "sprint_unknown"}[result]


def test_sprint_unknown_when_not_read_or_incomplete_and_never_when_off() -> None:
    assert run(stored(drop=("sprints",))).verdicts["sprint"].reason == "sprint_unknown"
    assert run(stored(incomplete=["sprints"])).verdicts["sprint"].reason == "sprint_unknown"
    off = inputs(rules=Rules(sprint="any"))
    assert run(stored(sprints=None), off).verdicts["sprint"].result == "pass"


def test_unblocked() -> None:
    assert run(stored(blocked={"value": False, "by": []})).verdicts["unblocked"].result == "pass"
    v = run(stored(blocked={"value": True, "by": ["AB-9"]})).verdicts["unblocked"]
    assert (v.result, v.reason) == ("fail", "unblocked")
    v = run(stored(blocked={"value": None, "by": []})).verdicts["unblocked"]
    assert (v.result, v.reason) == ("unknown", "blocked_unknown")
    v = run(stored(blocked={"value": False, "by": []}, incomplete=["blocked"])).verdicts[
        "unblocked"
    ]
    assert v.reason == "blocked_unknown"
    v = run(stored(blocked={"value": True, "by": []}, incomplete=["blocked"])).verdicts["unblocked"]
    assert v.reason == "unblocked"  # known blocked stays a fail
    assert run(stored(drop=("blocked",))).verdicts["unblocked"].reason == "blocked_unknown"
    off = inputs(rules=Rules(unblocked=False))
    assert (
        run(stored(blocked={"value": None, "by": []}), off).verdicts["unblocked"].result == "pass"
    )


def acct(account_id: str | None, name: str = "N") -> dict[str, Any]:
    return {"account_id": account_id, "display_name": name}


@pytest.mark.parametrize(
    ("setting", "assignee", "mine", "expected"),
    [
        ("me_or_none", None, ME, ("pass", None)),
        ("me_or_none", acct(ME), ME, ("pass", None)),
        ("me_or_none", acct("other"), ME, ("fail", "assignee")),
        ("me_or_none", acct(None), ME, ("fail", "assignee")),  # a null id never matches
        ("me_or_none", None, None, ("pass", None)),  # needs no account
        ("me_or_none", acct(ME), None, ("unknown", "me_unknown")),
        ("me", acct(ME), ME, ("pass", None)),
        ("me", None, ME, ("fail", "assignee")),
        ("me", None, None, ("fail", "assignee")),
        ("me", acct("other"), None, ("unknown", "me_unknown")),
        ("none", None, None, ("pass", None)),
        ("none", acct(ME), ME, ("fail", "assignee")),
        ("any", acct("other"), None, ("pass", None)),
        (False, acct("other"), None, ("pass", None)),
    ],
)
def test_assignee(
    setting: Any, assignee: Any, mine: str | None, expected: tuple[str, str | None]
) -> None:
    ri = inputs(rules=Rules(assignee=setting), account_id=mine)
    v = run(stored(assignee=assignee), ri).verdicts["assignee"]
    assert (v.result, v.reason) == expected


def test_assignee_unknown_when_incomplete_or_not_read() -> None:
    for t in (stored(incomplete=["assignee"]), stored(drop=("assignee",))):
        v = run(t).verdicts["assignee"]
        assert (v.result, v.reason) == ("unknown", "assignee_unknown")
    ri = inputs(rules=Rules(assignee="any"))
    assert run(stored(incomplete=["assignee"]), ri).verdicts["assignee"].result == "pass"


def par(key: str) -> dict[str, Any]:
    return {"key": key, "type": "Epic", "title": None}


def test_parent_allow_and_deny() -> None:
    deny = inputs(parent_deny=("EP-1",))
    assert run(stored(epic=par("EP-1")), deny).verdicts["parent"].reason == "parent"
    assert run(stored(parent=par("EP-1")), deny).verdicts["parent"].reason == "parent"
    assert run(stored(epic=par("EP-2")), deny).verdicts["parent"].result == "pass"
    assert run(stored(), deny).verdicts["parent"].result == "pass"
    allow = inputs(parent_allow=("EP-1",))
    assert run(stored(epic=par("EP-1")), allow).verdicts["parent"].result == "pass"
    assert (
        run(stored(parent=par("EP-1"), epic=par("EP-2")), allow).verdicts["parent"].result == "pass"
    )
    assert run(stored(epic=par("EP-2")), allow).verdicts["parent"].result == "fail"
    assert run(stored(), allow).verdicts["parent"].result == "fail"
    both = inputs(parent_allow=("EP-1",), parent_deny=("EP-1",))
    assert run(stored(epic=par("EP-1")), both).verdicts["parent"].result == "fail"  # deny wins


def test_parent_not_read_fails_closed_only_when_lists_are_configured() -> None:
    allow = inputs(parent_allow=("EP-1",))
    assert (
        run(stored(epic=par("EP-1"), incomplete=["parent"]), allow).verdicts["parent"].result
        == "fail"
    )
    deny = inputs(parent_deny=("EP-1",))
    assert run(stored(drop=("epic",)), deny).verdicts["parent"].result == "fail"
    assert run(stored(drop=("epic", "parent"))).verdicts["parent"].result == "pass"
    # a known deny hit fails whatever else is unknown
    assert (
        run(stored(epic=par("EP-1"), incomplete=["parent"]), deny).verdicts["parent"].result
        == "fail"
    )


# -- reasons, pins ----------------------------------------------------------------------------


def test_reason_is_the_first_non_pass_verdict_in_table_order() -> None:
    t = stored(status={"name": "Done", "category": "done"}, estimate=None)
    e = run(t, claimed=True)
    assert e.reason == "done"
    assert e.verdicts["claimed"].result == "fail" and e.verdicts["pointed"].result == "fail"
    e = run(stored(estimate=None, incomplete=["assignee"]))
    assert e.reason == "pointed"
    e = run(stored(estimate=5, incomplete=["estimate"]))
    assert e.reason == "estimate_unknown" and not e.eligible


def test_a_pin_overrides_soft_rules_but_not_hard_ones() -> None:
    t = stored(estimate=None, blocked={"value": None, "by": []})
    e = run(t, pinned=True)
    assert e.eligible and e.reason is None and not e.pinned_blocked
    assert e.verdicts["pointed"].overridden_by_pin and e.verdicts["unblocked"].overridden_by_pin
    assert e.verdicts["pointed"].result == "fail"  # the verdict itself is unchanged
    assert not e.verdicts["sprint"].overridden_by_pin  # passes are never marked
    assert e.overridden == ("pointed", "unblocked")
    assert not run(t).verdicts["pointed"].overridden_by_pin


def test_a_pinned_ticket_failing_a_hard_rule_is_pinned_blocked() -> None:
    e = run(stored(), pinned=True, claimed=True)
    assert not e.eligible and e.pinned_blocked and e.reason == "claimed"
    assert not run(stored(), claimed=True).pinned_blocked  # not pinned: just ineligible
    e = run(stored(status={"name": "Done", "category": "done"}, estimate=None), pinned=True)
    assert e.pinned_blocked and e.reason == "done"
    assert e.verdicts["pointed"].overridden_by_pin  # still reported, for the warnings


def test_default_rules_are_the_config_defaults() -> None:
    ri = RuleInputs.default(HiddenRules(), None)
    assert ri.rules == Rules() and ri.parent_allow == () and ri.parent_deny == ()


def test_inputs_for_a_board() -> None:
    from ticket_queue.config_model import Board

    board = Board.model_validate(
        {
            "site": "main",
            "source": {"query": "q"},
            "parent_deny": ["ep-1"],
            "rules": {"pointed": False},
        }
    )
    ri = RuleInputs.for_board(board, HiddenRules(), ME)
    assert ri.parent_deny == ("EP-1",) and ri.rules.pointed is False and ri.account_id == ME


# -- hostile ----------------------------------------------------------------------------------


def test_hostile_text_never_reaches_a_verdict() -> None:
    evil = "\x1b[31mevil‮"
    t = stored(
        title=evil,
        labels=[evil],
        status={"name": evil, "category": "indeterminate"},
        assignee=acct("x", evil),
    )
    e = run(t)
    dumped = json.dumps(e.to_json())
    assert "evil" not in dumped and "\x1b" not in dumped
    assert {v.reason for v in e.verdicts.values()} <= set(rules.REASONS) | {None}


def test_garbage_shaped_stored_fields_never_crash() -> None:
    t = replace(
        stored(),
        fields={
            "site": "main",
            "key": "AB-1",
            "sprints": "x",
            "blocked": [],
            "epic": 3,
            "assignee": 5,
            "status": "s",
            "incomplete": "estimate",
        },
    )
    ri = inputs(parent_allow=("EP-1",), hidden=HiddenRules(labels=["a"]))
    e = run(t, ri)
    assert not e.eligible
    assert all(
        v.result in ("fail", "unknown")
        for r, v in e.verdicts.items()
        if r not in ("done", "gone", "claimed", "skipped")
    )


def test_huge_label_list_with_max_patterns_stays_bounded() -> None:
    ri = inputs(hidden=HiddenRules(labels=["*a" * 60 + "b"] * 100))
    t = stored(labels=["a" * 256] * 5)
    start = time.monotonic()
    assert run(t, ri).verdicts["hidden"].result == "pass"
    assert time.monotonic() - start < 5


def test_evaluation_is_deterministic_and_pure() -> None:
    t = stored(estimate=None)
    assert run(t) == run(t)
