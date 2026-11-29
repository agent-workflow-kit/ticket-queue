"""The TicketFields adapter over a stored ticket and its joined facts."""
# ruff: noqa: E501

from __future__ import annotations

import dataclasses
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.ordering import make_candidate, rank
from ticket_queue.query import FIELDS, UNKNOWN, Budget, Kind, evaluate, parse
from ticket_queue.query.evaluator import Eval
from ticket_queue.rules import RuleInputs, StoreFacts
from ticket_queue.scoring import ScoreSettings
from ticket_queue.ticketfields import ClaimFacts, JoinedFacts, StoredTicketFields, fields_for

from .storedhelpers import ACTIVE, FUTURE, degraded, stored, tombstone

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
ME = "acct-me"
MINE = {"account_id": ME, "display_name": "Me"}
OTHER = {"account_id": "acct-x", "display_name": "Xavier"}


def view(t: Any = None, *, now: datetime = NOW, **facts: Any) -> StoredTicketFields:
    base: dict[str, Any] = {
        "board": "b",
        "eligible": True,
        "score": Decimal("12.50"),
        "position": 3,
        "account_id": ME,
    }
    base.update(facts)
    return StoredTicketFields(t if t is not None else stored(), JoinedFacts(**base), now=now)


def get(field: str, t: Any = None, **facts: Any) -> object:
    return view(t, **facts).get(field)


# -- every field is answered and fits the evaluator -------------------------------------------


@pytest.mark.parametrize("name", sorted(FIELDS))
def test_every_field_answers_without_raising_for_a_normal_and_a_hostile_ticket(name: str) -> None:
    hostile = stored(
        raw={
            k: [object]
            for k in (
                "title",
                "status",
                "type",
                "priority",
                "assignee",
                "reporter",
                "epic",
                "parent",
                "sprints",
                "labels",
                "estimate",
                "due_date",
                "created",
                "updated",
                "blocked",
            )
        }
    )
    for t in (stored(), hostile, tombstone(), degraded(), stored(drop=("title", "created"))):
        v = view(
            t,
            claim=ClaimFacts("h", ("k=v",)),
            pinned=True,
            skipped=True,
            rerank_position=2,
            failures=1,
        )
        v.get(name)
        kind = FIELDS[name].kind
        if kind is Kind.BOOL:
            Eval(v, Budget()).bool_field(name)  # raises TypeError on a non-bool
        elif kind is not Kind.FREE_TEXT:
            Eval(v, Budget()).vals(name)  # raises TypeError on a wrong-typed value


def test_an_unknown_field_name_is_a_programming_error() -> None:
    with pytest.raises(KeyError):
        get("nope")


# -- content fields ---------------------------------------------------------------------------


def test_text_fields_of_a_normal_ticket() -> None:
    t = stored(
        "AB-12",
        title="Fix it",
        status={"name": "In Progress", "category": "indeterminate"},
        type={"name": "Bug", "subtask": False},
        priority={"name": "High", "rank": 1},
        assignee=OTHER,
        epic={"key": "EP-1", "type": "Epic", "title": None},
        parent={"key": "AB-3", "type": "Story", "title": None},
    )
    assert get("key", t) == "AB-12"
    assert get("project", t) == "AB"
    assert get("title", t) == "Fix it"
    assert get("status", t) == "In Progress"
    assert get("category", t) == "indeterminate"
    assert get("type", t) == "Bug"
    assert get("priority", t) == "High"
    assert get("assignee", t) == "Xavier"  # the display name
    assert get("reporter", t) == "Rita"
    assert get("epic", t) == "EP-1"
    assert get("parent", t) == "AB-3"


def test_known_absent_values_are_none_or_empty() -> None:
    t = stored(
        assignee=None,
        priority=None,
        epic=None,
        parent=None,
        sprints=[],
        labels=[],
        due_date=None,
        estimate=None,
    )
    for f in ("assignee", "priority", "epic", "parent", "due", "estimate"):
        assert get(f, t) is None
    assert get("sprint", t) == frozenset() and get("labels", t) == frozenset()


def test_sets_and_sprints() -> None:
    t = stored(labels=["b", "a"], sprints=[ACTIVE, FUTURE])
    assert get("labels", t) == frozenset({"a", "b"})
    assert get("sprint", t) == frozenset({"S1", "S2"})


def test_project_of_a_key_without_a_number_is_the_whole_key() -> None:
    assert get("project", stored("AB-1")) == "AB"
    assert get("project", stored("A_B-2")) == "A_B"
    assert get("project", dataclasses.replace(stored("AB-1"), key="weird")) == "weird"


def test_project_splits_at_the_last_dash_for_every_key() -> None:
    assert get("project", dataclasses.replace(stored("AB-1"), key="A-B-3")) == "A-B"
    assert get("project", dataclasses.replace(stored("AB-1"), key="ABC")) == "ABC"


def test_fields_named_in_incomplete_or_never_read_are_unknown() -> None:
    t = stored(
        incomplete=["title", "labels", "sprints", "assignee", "estimate", "created", "due_date"]
    )
    for f in ("title", "labels", "sprint", "assignee", "estimate", "age", "due", "pointed"):
        assert get(f, t) is UNKNOWN, f
    for f in ("status", "category", "type", "priority", "reporter", "updated"):
        assert (
            get(f, stored(drop=("status", "type", "priority", "reporter", "updated"))) is UNKNOWN
        ), f


@pytest.mark.parametrize(
    "bad",
    [5, [], {}, "x", None, {"name": 3}, {"key": 3}, {"display_name": None}],
)
def test_wrong_shapes_are_unknown_never_a_type_error(bad: Any) -> None:
    t = stored(
        raw={
            n: bad
            for n in (
                "title",
                "status",
                "type",
                "priority",
                "assignee",
                "reporter",
                "epic",
                "parent",
                "sprints",
                "labels",
                "estimate",
                "due_date",
                "created",
                "updated",
            )
        }
    )
    for f in FIELDS:
        v = view(t)
        if f in ("text",):
            continue
        if FIELDS[f].kind is Kind.BOOL:
            Eval(v, Budget()).bool_field(f)
        else:
            Eval(v, Budget()).vals(f)  # raises TypeError on a wrong-typed value


def test_a_list_with_a_non_text_element_is_unknown_as_a_whole() -> None:
    assert get("labels", stored(raw={"labels": ["a", 3]})) is UNKNOWN
    assert get("sprint", stored(raw={"sprints": [{"name": "S"}, "x"]})) is UNKNOWN


# -- numbers and durations --------------------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [(3, 3), (0, 0), (2.5, Decimal("2.5")), (-1, -1)])
def test_estimate(value: Any, expected: Any) -> None:
    out = get("estimate", stored(raw={"estimate": value}))
    assert out == expected and not isinstance(out, bool)


@pytest.mark.parametrize("bad", [True, "3", math.nan, math.inf, -math.inf, [1]])
def test_estimate_wrong_or_non_finite_is_unknown(bad: Any) -> None:
    assert get("estimate", stored(raw={"estimate": bad})) is UNKNOWN


def test_age_and_updated_are_measured_against_the_one_now() -> None:
    t = stored(created="2026-11-27T12:00:00Z", updated="2026-11-29T11:30:00Z")
    assert get("age", t) == timedelta(days=2)
    assert get("updated", t) == timedelta(minutes=30)
    later = datetime(2026, 11, 30, 12, tzinfo=UTC)
    assert view(t, now=later).get("age") == timedelta(days=3)


def test_age_of_a_future_created_is_negative_and_null_or_garbage_is_unknown() -> None:
    assert get("age", stored(created="2026-12-01T12:00:00Z")) == timedelta(days=-2)
    assert get("age", stored(created=None)) is UNKNOWN
    assert get("age", stored(raw={"created": "yesterday"})) is UNKNOWN
    assert get("updated", stored(updated=None)) is UNKNOWN


def test_due_is_whole_days_to_the_due_date_by_the_utc_date() -> None:
    assert get("due", stored(due_date="2026-12-04")) == timedelta(days=5)
    assert get("due", stored(due_date="2026-11-29")) == timedelta(0)
    assert get("due", stored(due_date="2026-11-20")) == timedelta(days=-9)
    assert get("due", stored(due_date=None)) is None
    assert get("due", stored(raw={"due_date": "soon"})) is UNKNOWN
    est = datetime(2026, 11, 29, 22, 0, tzinfo=timezone_minus(5))  # 03:00 UTC on the 30th
    assert view(stored(due_date="2026-11-30"), now=est).get("due") == timedelta(0)


def timezone_minus(hours: int) -> Any:
    from datetime import timezone

    return timezone(timedelta(hours=-hours))


def test_a_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone"):
        view(now=datetime(2026, 1, 1))


# -- booleans ---------------------------------------------------------------------------------


def test_pointed_reads_the_estimate_with_the_rules_unknown_case() -> None:
    assert get("pointed", stored(estimate=3)) is True
    assert get("pointed", stored(estimate=None)) is False
    assert get("pointed", stored(drop=("estimate",))) is UNKNOWN
    assert get("pointed", stored(incomplete=["estimate"])) is UNKNOWN


def test_blocked_reads_the_value_with_the_rules_unknown_case() -> None:
    assert get("blocked", stored(blocked={"value": True, "by": []})) is True
    assert get("blocked", stored(blocked={"value": False, "by": []})) is False
    assert get("blocked", stored(blocked={"value": None, "by": []})) is UNKNOWN
    assert (
        get("blocked", stored(blocked={"value": False, "by": []}, incomplete=["blocked"]))
        is UNKNOWN
    )
    # a known block stays known even when the rest was cut off
    assert get("blocked", stored(blocked={"value": True, "by": []}, incomplete=["blocked"])) is True
    assert get("blocked", stored(drop=("blocked",))) is UNKNOWN


def test_joined_booleans_are_known_even_for_a_tombstone() -> None:
    for t in (stored(), tombstone(), degraded()):
        v = view(t, claim=ClaimFacts("me", ()), pinned=True, skipped=True, eligible=False)
        assert v.get("claimed") is True and v.get("pinned") is True and v.get("skipped") is True
        assert v.get("eligible") is False
    v = view()
    assert (v.get("claimed"), v.get("pinned"), v.get("skipped"), v.get("eligible")) == (
        False,
        False,
        False,
        True,
    )


def test_mine_and_overdue_are_answered_like_their_rewrites() -> None:
    assert get("mine", stored(assignee=MINE)) is True
    assert get("mine", stored(assignee=OTHER)) is False
    assert get("mine", stored(assignee=None)) is False
    assert get("mine", stored(assignee=MINE), account_id=None) is UNKNOWN
    assert get("overdue", stored(due_date="2026-11-01")) is True
    assert get("overdue", stored(due_date="2026-12-01")) is False
    assert get("overdue", stored(due_date=None)) is False
    assert get("overdue", stored(raw={"due_date": "x"})) is UNKNOWN


# -- joined facts -----------------------------------------------------------------------------


def test_joined_values() -> None:
    kw: dict[str, Any] = {
        "claim": ClaimFacts("alice", ("repo=x", "wave=2")),
        "rerank_position": 4,
        "failures": 2,
    }
    assert get("board", **kw) == "b"
    assert get("holder", **kw) == "alice"
    assert get("claim_label", **kw) == frozenset({"repo=x", "wave=2"})
    assert get("score", **kw) == Decimal("12.50")
    assert get("position", **kw) == 3
    assert get("rerank_position", **kw) == 4
    assert get("failures", **kw) == 2


def test_no_claim_pool_or_position_are_known_absent() -> None:
    assert get("holder") is None
    assert get("claim_label") == frozenset()
    assert get("board", board=None) is None
    assert get("position", position=None) is None  # an ineligible ticket
    assert get("rerank_position") is None
    assert get("score", score=None) is None
    assert get("failures") == 0


def test_a_tombstone_or_degraded_row_is_unknown_for_every_ticket_content_field() -> None:
    content = (
        "title",
        "status",
        "category",
        "type",
        "priority",
        "assignee",
        "reporter",
        "epic",
        "parent",
        "sprint",
        "labels",
        "estimate",
        "age",
        "updated",
        "due",
        "pointed",
        "blocked",
        "mine",
        "overdue",
    )
    for t in (tombstone(), degraded()):
        v = view(t)
        for f in content:
            assert v.get(f) is UNKNOWN, (t, f)
        assert v.is_me("assignee") is None and v.is_me("reporter") is None
        assert v.get("key") == "AB-1"  # identity and joined facts stay known
        assert v.get("board") == "b" and v.get("position") == 3


# -- is_me ------------------------------------------------------------------------------------


def test_is_me() -> None:
    t = stored(assignee=MINE, reporter=OTHER)
    assert view(t).is_me("assignee") is True
    assert view(t).is_me("reporter") is False
    assert view(stored(assignee=None)).is_me("assignee") is False


def test_is_me_unknown_cases() -> None:
    t = stored(assignee=MINE)
    assert view(t, account_id=None).is_me("assignee") is None
    assert view(t, account_id="").is_me("assignee") is None
    assert view(stored(incomplete=["assignee"], assignee=MINE)).is_me("assignee") is None
    assert view(stored(drop=("reporter",))).is_me("reporter") is None
    assert view(stored(raw={"assignee": "me"})).is_me("assignee") is None
    assert view(stored(raw={"assignee": {"account_id": 5}})).is_me("assignee") is False
    assert view(t).is_me("title") is None


# -- through the engine -----------------------------------------------------------------------


def run(text: str, t: Any, **facts: Any) -> bool:
    q = parse(text)
    return evaluate(q, view(t, **facts)) is True


def test_queries_over_the_adapter() -> None:
    t = stored(assignee=MINE, due_date="2026-12-01", labels=["x"], sprints=[ACTIVE], estimate=5)
    assert run("mine AND due < 7d AND labels = 'x' AND sprint = 's1'", t)
    assert run("score > 10 AND position = 3 AND eligible AND NOT claimed", t)
    assert run("age < 30d AND estimate >= 5 AND pointed", t)
    assert not run("assignee = me", stored(assignee=OTHER))
    assert run("position IS NULL", t, position=None)
    assert run("holder = 'alice' AND claimed", t, claim=ClaimFacts("alice", ()))


def test_a_hostile_title_is_only_data_to_the_engine() -> None:
    t = stored(title="x'; DROP\x1b[31m" + "%" * 50, labels=["\x00"])
    assert run("title LIKE '%DROP%'", t)
    assert not run("title = 'y'", t)


# -- fields_for -------------------------------------------------------------------------------


def test_fields_for_a_ranked_ticket_joins_position_score_board_and_pin() -> None:
    inputs = RuleInputs.default(HiddenRules(), ME)
    kw: dict[str, Any] = dict(
        inputs=inputs, settings=ScoreSettings.default(), account_id=ME, now=NOW
    )
    a = make_candidate(stored("AB-1", sprints=[ACTIVE]), board="b", facts=StoreFacts(), **kw)
    p = make_candidate(
        stored("AB-2", sprints=[ACTIVE]),
        board="b",
        facts=StoreFacts(pinned=True),
        pin_index=0,
        **kw,
    )
    n = make_candidate(
        stored("AB-3"), board="b", facts=StoreFacts(), **kw
    )  # no sprint: ineligible? (default rules)
    ranked = rank([a, p, n])
    by_key = {r.candidate.ticket.key: r for r in ranked}
    fa = fields_for(by_key["AB-1"], now=NOW, account_id=ME)
    fp = fields_for(by_key["AB-2"], now=NOW, account_id=ME)
    assert fp.get("pinned") is True and fp.get("position") == 1
    assert fa.get("pinned") is False and fa.get("position") == by_key["AB-1"].position
    assert fa.get("score") == a.effective
    assert fa.get("board") == "b" and fa.get("eligible") is True
    fn = fields_for(by_key["AB-3"], now=NOW, account_id=ME, skipped=True, claim=ClaimFacts("h", ()))
    assert fn.get("skipped") is True and fn.get("claimed") is True
    assert fn.get("position") == by_key["AB-3"].position
