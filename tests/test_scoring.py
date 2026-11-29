"""Scoring: signals, weights, exact arithmetic, unknown and none cases, hostile stored values."""
# ruff: noqa: E501

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from ticket_queue.config_model import Board, Signals, Weights
from ticket_queue.scoring import (
    SIGNALS,
    ScoreSettings,
    Term,
    round_half_up,
    score_ticket,
)

from .storedhelpers import ACTIVE, CLOSED, FUTURE, degraded, stored, tombstone

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
ME = "acct-me"


def board(**over: Any) -> Board:
    return Board.model_validate({"source": {"projects": ["AB"]}, **over})


def settings(**over: Any) -> ScoreSettings:
    return ScoreSettings.from_board(board(**over))


def terms(t: Any, st: ScoreSettings | None = None, account: str | None = ME) -> dict[str, Term]:
    score = score_ticket(t, st or settings(), account_id=account, now=NOW)
    return {x.signal: x for x in score.terms}


def norm(t: Any, signal: str, st: ScoreSettings | None = None, account: str | None = ME) -> Any:
    term = terms(t, st, account)[signal]
    return term.state, term.normalized


def test_the_signals_are_in_the_documented_order() -> None:
    assert SIGNALS == ("priority", "sprint", "epic", "due", "assignee", "age", "labels", "size")
    assert tuple(terms(stored())) == SIGNALS


# -- rounding ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "places", "expected"),
    [
        (Fraction(1, 200), 2, "0.01"),  # 0.005 rounds half up
        (Fraction(1, 300), 2, "0.00"),
        (Fraction(5, 2), 0, "3"),
        (Fraction(-1, 200), 2, "0.00"),  # half up is toward +infinity
        (Fraction(12345, 100000), 4, "0.1235"),
        (Fraction(0), 2, "0.00"),
    ],
)
def test_round_half_up_is_exact(value: Fraction, places: int, expected: str) -> None:
    out = round_half_up(value, places)
    assert str(out) == expected
    assert isinstance(out, Decimal)


# -- priority ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Highest", 1),
        ("High", Fraction(3, 4)),
        ("Medium", Fraction(1, 2)),
        ("Low", Fraction(1, 4)),
        ("Lowest", 0),
        ("hIgH", Fraction(3, 4)),  # case-insensitive
    ],
)
def test_priority_defaults(name: str, expected: Any) -> None:
    t = stored(priority={"name": name, "rank": 2})
    assert norm(t, "priority") == ("value", Fraction(expected))


def test_priority_map_entries_overlay_the_defaults_case_insensitively() -> None:
    st = settings(signals={"priority_map": {"high": 0.9, "Urgent": 1}})
    assert norm(stored(priority={"name": "High", "rank": 1}), "priority", st) == (
        "value",
        Fraction(9, 10),
    )
    assert norm(stored(priority={"name": "URGENT", "rank": 0}), "priority", st) == ("value", 1)


@pytest.mark.parametrize(
    ("rank", "levels", "expected"),
    [
        (0, 5, 1),
        (1, 5, Fraction(3, 4)),
        (4, 5, 0),
        (9, 5, 0),
        (1, 2, 0),
        (0, 2, 1),
        (3, 100, Fraction(96, 99)),
    ],
)
def test_priority_unmapped_name_falls_back_to_rank(rank: int, levels: int, expected: Any) -> None:
    st = settings(signals={"priority_levels": levels})
    t = stored(priority={"name": "Weird", "rank": rank})
    assert norm(t, "priority", st) == ("value", Fraction(expected))


def test_priority_unmapped_name_without_rank_is_unknown() -> None:
    assert norm(stored(priority={"name": "Weird", "rank": None}), "priority") == ("unknown", None)


def test_priority_null_is_none() -> None:
    assert norm(stored(priority=None), "priority") == ("none", Fraction(0))


def test_priority_unread_or_incomplete_is_unknown() -> None:
    assert norm(stored(drop=("priority",)), "priority") == ("unknown", None)
    assert norm(stored(incomplete=["priority"]), "priority") == ("unknown", None)


def test_priority_wrong_shapes_never_raise() -> None:
    for bad in (
        "High",
        3,
        [],
        {"name": 5, "rank": 1},
        {"rank": 1},
        {"name": "x", "rank": True},
        {"name": "x", "rank": -4},
    ):
        state, _ = norm(stored(raw={"priority": bad}), "priority")
        assert state in ("unknown", "value")
    # a negative rank never lifts a fallback above 1; a bool rank is not a rank
    assert norm(stored(raw={"priority": {"name": "x", "rank": -4}}), "priority") == (
        "value",
        Fraction(1),
    )
    assert norm(stored(raw={"priority": {"name": "x", "rank": True}}), "priority") == (
        "unknown",
        None,
    )


# -- sprint -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sprints", "state", "expected"),
    [
        ([ACTIVE], "value", 1),
        ([FUTURE], "value", Fraction(3, 10)),
        ([FUTURE, ACTIVE], "value", 1),
        ([CLOSED], "value", 0),
        ([], "none", 0),
    ],
)
def test_sprint(sprints: list[Any], state: str, expected: Any) -> None:
    assert norm(stored(sprints=sprints), "sprint") == (state, Fraction(expected))


def test_sprint_settings_apply() -> None:
    st = settings(signals={"sprint": {"active": 0.8, "future": 0.1}})
    assert norm(stored(sprints=[ACTIVE]), "sprint", st) == ("value", Fraction(4, 5))
    assert norm(stored(sprints=[FUTURE]), "sprint", st) == ("value", Fraction(1, 10))


def test_sprint_unknown_cases() -> None:
    assert norm(stored(raw={"sprints": None}), "sprint") == ("unknown", None)
    assert norm(stored(drop=("sprints",)), "sprint") == ("unknown", None)
    assert norm(stored(incomplete=["sprints"], sprints=[ACTIVE]), "sprint") == ("unknown", None)
    assert norm(stored(raw={"sprints": "active"}), "sprint") == ("unknown", None)
    assert norm(stored(raw={"sprints": ["active", 3, {"state": 7}]}), "sprint") == (
        "unknown",
        None,
    )


def test_sprint_unhashable_or_stateless_entries_never_raise_and_read_unknown() -> None:
    for bad in ([{"state": ["x"]}], [{"state": {"a": 1}}], [1, "x"], [{}], [{"state": None}]):
        assert norm(stored(raw={"sprints": bad}), "sprint") == ("unknown", None)
    # a mixed list keeps the readable entries' answer
    assert norm(stored(raw={"sprints": [{"state": ["x"]}, ACTIVE]}), "sprint") == (
        "value",
        Fraction(1),
    )
    assert norm(stored(raw={"sprints": [1, CLOSED]}), "sprint") == ("value", Fraction(0))


def test_display_of_hostile_values_is_bounded_and_never_raises() -> None:
    assert norm(stored(raw={"estimate": 10**5000}), "size")[0] in ("value", "unknown")
    big = list(range(200_000))
    t = terms(stored(raw={"due_date": big}))["due"]
    assert t.state == "unknown"
    assert t.raw is not None and len(t.raw) <= 200
    t = terms(stored(raw={"due_date": {str(i): i for i in range(50_000)}}))["due"]
    assert t.raw is not None and len(t.raw) <= 200
    assert terms(stored(raw={"created": 10**5000}))["age"].state == "unknown"


def test_labels_and_sprints_reads_are_capped() -> None:
    st = settings(signals={"label_bonus": {"hit": 1}})
    # exactly MAX_ITEMS still reads normally, including the last position
    labels = ["x"] * 9_999 + ["hit"]
    assert norm(stored(raw={"labels": labels}), "labels", st) == ("value", Fraction(1))
    sprints = [CLOSED] * 9_999 + [ACTIVE]
    assert norm(stored(raw={"sprints": sprints}), "sprint") == ("value", Fraction(1))
    # one more reads as unknown, never truncated
    assert norm(stored(raw={"labels": [*labels, "x"]}), "labels", st)[0] == "unknown"
    assert norm(stored(raw={"sprints": [*sprints, CLOSED]}), "sprint")[0] == "unknown"


# -- epic -------------------------------------------------------------------------------------


def test_epic_index_gives_one_minus_i_over_n() -> None:
    st = settings(prioritized_epics=["EP-1", "EP-2", "EP-3", "EP-4"])
    expected = {
        "EP-1": Fraction(1),
        "EP-2": Fraction(3, 4),
        "EP-3": Fraction(1, 2),
        "EP-4": Fraction(1, 4),
    }
    for key, value in expected.items():
        t = stored(epic={"key": key, "type": "Epic", "title": None})
        assert norm(t, "epic", st) == ("value", value)


def test_epic_takes_the_higher_of_epic_and_parent() -> None:
    st = settings(prioritized_epics=["EP-1", "EP-2"])
    t = stored(
        epic={"key": "EP-2", "type": "Epic", "title": None},
        parent={"key": "EP-1", "type": "Story", "title": None},
    )
    assert norm(t, "epic", st) == ("value", Fraction(1))


def test_epic_not_listed_or_no_list_is_zero_never_unknown() -> None:
    st = settings(prioritized_epics=["EP-1"])
    assert norm(stored(epic={"key": "EP-9", "type": "Epic", "title": None}), "epic", st) == (
        "value",
        Fraction(0),
    )
    assert norm(stored(), "epic", st) == ("value", Fraction(0))
    assert norm(stored(), "epic") == ("value", Fraction(0))
    for t in (stored(drop=("epic", "parent")), stored(incomplete=["epic", "parent"])):
        assert norm(t, "epic", st)[0] == "value"


def test_epic_key_matches_case_insensitively_and_wrong_shapes_are_zero() -> None:
    st = settings(prioritized_epics=["EP-1"])
    assert norm(stored(raw={"epic": {"key": "ep-1"}}), "epic", st) == ("value", Fraction(1))
    for bad in ("EP-1", 5, {"key": 5}, {"key": None}, []):
        assert norm(stored(raw={"epic": bad, "parent": bad}), "epic", st) == ("value", Fraction(0))


# -- due --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("due", "expected"),
    [
        ("2026-11-29", 1),  # d = 0
        ("2026-12-02", 1),  # d = 3
        ("2026-12-03", Fraction(26, 27)),  # d = 4
        ("2026-12-14", Fraction(15, 27)),  # d = 15
        ("2026-12-28", Fraction(1, 27)),  # d = 29
        ("2026-12-29", 0),  # d = 30
        ("2027-06-01", 0),
        ("2026-11-01", 1),  # overdue
        ("1999-01-01", 1),  # long overdue
    ],
)
def test_due_boundaries(due: str, expected: Any) -> None:
    assert norm(stored(due_date=due), "due") == ("value", Fraction(expected))


def test_due_uses_the_utc_date_of_now() -> None:
    from datetime import timedelta, timezone

    late = datetime(
        2026, 11, 29, 23, 30, tzinfo=timezone(timedelta(hours=-5))
    )  # 04:30 UTC on the 30th
    score = score_ticket(stored(due_date="2026-12-03"), settings(), account_id=ME, now=late)
    term = {x.signal: x for x in score.terms}["due"]
    assert term.normalized == Fraction(1)  # d = 3 against 2026-11-30


def test_due_none_unknown_and_garbage() -> None:
    assert norm(stored(due_date=None), "due") == ("none", Fraction(0))
    assert norm(stored(drop=("due_date",)), "due") == ("unknown", None)
    assert norm(stored(incomplete=["due_date"]), "due") == ("unknown", None)
    for bad in (
        "2026-13-45",
        "20261129",
        "2026-11-29T00:00:00Z",
        "",
        " 2026-11-29",
        "0000-00-00",
        20261129,
        "２０２６-11-29",
        "9999-12-31\n",
    ):
        assert norm(stored(raw={"due_date": bad}), "due") == ("unknown", None)


# -- assignee ---------------------------------------------------------------------------------


def test_assignee() -> None:
    mine = {"account_id": ME, "display_name": "Me"}
    other = {"account_id": "acct-x", "display_name": "X"}
    assert norm(stored(assignee=mine), "assignee") == ("value", Fraction(1))
    assert norm(stored(assignee=other), "assignee") == ("value", Fraction(0))
    assert norm(stored(assignee=None), "assignee") == ("value", Fraction(0))


def test_assignee_unknown_cases() -> None:
    mine = {"account_id": ME, "display_name": "Me"}
    assert norm(stored(assignee=mine), "assignee", account=None) == ("unknown", None)
    assert norm(stored(assignee=None), "assignee", account="") == ("unknown", None)
    assert norm(stored(drop=("assignee",)), "assignee") == ("unknown", None)
    assert norm(stored(assignee=mine, incomplete=["assignee"]), "assignee") == ("unknown", None)
    assert norm(stored(raw={"assignee": "me"}), "assignee") == ("unknown", None)
    assert norm(stored(raw={"assignee": {"account_id": 5}}), "assignee") == ("value", Fraction(0))


# -- age --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("created", "expected"),
    [
        ("2026-11-29T00:00:01Z", 0),
        ("2026-11-28T23:59:59Z", Fraction(1, 90)),  # by UTC date, not by 24 hours
        ("2026-10-01T00:00:00Z", Fraction(59, 90)),
        ("2026-09-00T00:00:00Z", None),
        ("2026-08-31T00:00:00Z", 1),  # exactly 90 days
        ("2020-01-01T00:00:00Z", 1),
        ("2027-01-01T00:00:00Z", 0),  # created in the future: clamped to 0
        ("9999-12-31T23:59:59Z", 0),
    ],
)
def test_age(created: str, expected: Any) -> None:
    got = (
        norm(stored(created=created), "age")
        if expected is not None
        else norm(stored(raw={"created": created}), "age")
    )
    assert got == (("value", Fraction(expected)) if expected is not None else ("unknown", None))


def test_age_unknown_cases() -> None:
    assert norm(stored(created=None), "age") == ("unknown", None)
    assert norm(stored(drop=("created",)), "age") == ("unknown", None)
    assert norm(stored(incomplete=["created"]), "age") == ("unknown", None)
    for bad in (5, "yesterday", "2026-11-01", "2026-11-01T10:00:00+00:00", "0000-01-01T00:00:00Z"):
        assert norm(stored(raw={"created": bad}), "age") == ("unknown", None)


# -- labels -----------------------------------------------------------------------------------


def test_labels_sum_is_capped_at_one_and_counts_each_label_once() -> None:
    st = settings(signals={"label_bonus": {"a": 0.4, "b": 0.5, "c": 0.3}})
    assert norm(stored(labels=["a"]), "labels", st) == ("value", Fraction(2, 5))
    assert norm(stored(labels=["a", "b"]), "labels", st) == ("value", Fraction(9, 10))
    assert norm(stored(labels=["a", "b", "c"]), "labels", st) == ("value", Fraction(1))
    assert norm(stored(raw={"labels": ["a", "a", "a"]}), "labels", st) == ("value", Fraction(2, 5))
    assert norm(stored(labels=["zzz"]), "labels", st) == ("value", Fraction(0))


def test_labels_is_never_unknown() -> None:
    st = settings(signals={"label_bonus": {"a": 1}})
    for t in (
        stored(drop=("labels",)),
        stored(incomplete=["labels"]),
        stored(raw={"labels": "a"}),
        stored(raw={"labels": [1, None, "a"]}),
    ):
        assert norm(t, "labels", st)[0] == "value"
    assert norm(stored(raw={"labels": [1, None, "a"]}), "labels", st) == ("value", Fraction(1))


# -- size -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("estimate", "expected"),
    [
        (0, 1),
        (13, 0),
        (26, 0),
        (3, Fraction(10, 13)),
        (6.5, Fraction(1, 2)),
        (-5, 1),
        (1e308, 0),
        (0.5, Fraction(25, 26)),
    ],
)
def test_size(estimate: Any, expected: Any) -> None:
    assert norm(stored(raw={"estimate": estimate}), "size") == ("value", Fraction(expected))


def test_size_unknown_cases() -> None:
    assert norm(stored(estimate=None), "size") == ("unknown", None)
    assert norm(stored(drop=("estimate",)), "size") == ("unknown", None)
    assert norm(stored(incomplete=["estimate"]), "size") == ("unknown", None)
    for bad in (True, "3", [3], {"a": 1}, math.nan, math.inf, -math.inf):
        assert norm(stored(raw={"estimate": bad}), "size") == ("unknown", None)


# -- totals -----------------------------------------------------------------------------------


def test_default_total_of_a_known_ticket() -> None:
    t = stored(
        priority={"name": "High", "rank": 1},
        sprints=[ACTIVE],
        due_date="2026-12-14",
        assignee={"account_id": ME, "display_name": "Me"},
        created="2026-10-01T00:00:00Z",
    )
    score = score_ticket(t, settings(), account_id=ME, now=NOW)
    # 40*3/4 + 25 + 20*0 + 20*15/27 + 10 + 5*59/90
    exact = Fraction(30) + 25 + Fraction(300, 27) + 10 + Fraction(295, 90)
    assert score.exact == exact
    assert score.total == round_half_up(exact, 2) == Decimal("79.39")
    assert sum(x.contribution for x in score.terms) == score.exact


def test_total_is_rounded_once_at_the_end() -> None:
    # three terms of 1/3 * 1 each: summing rounded terms would give 0.99; the exact sum is 1.
    st = settings(
        weights={
            "priority": 1,
            "sprint": 0,
            "epic": 0,
            "due": 1,
            "assignee": 0,
            "age": 0,
            "labels": 0,
            "size": 1,
        }
    )
    t = stored(priority={"name": "High", "rank": 1}, due_date="2026-12-14", estimate=7)
    exact = Fraction(3, 4) + Fraction(15, 27) + Fraction(6, 13)
    assert score_ticket(t, st, account_id=ME, now=NOW).total == round_half_up(exact, 2)


def test_unknown_and_none_contribute_zero() -> None:
    t = stored(priority=None, sprints=[], due_date=None, estimate=None, created=None)
    out = terms(t)
    assert out["priority"].state == "none" and out["priority"].contribution == 0
    assert (
        out["age"].state == "unknown"
        and out["age"].contribution == 0
        and out["age"].normalized is None
    )
    assert out["age"].weight == 5


def test_weights_scale_contributions_and_zero_weight_terms_are_still_listed() -> None:
    st = settings(weights={"priority": 100, "labels": 0})
    out = terms(stored(priority={"name": "Highest", "rank": 0}), st)
    assert out["priority"].contribution == 100
    assert out["labels"].weight == 0 and out["labels"].contribution == 0


def test_score_depends_only_on_its_inputs() -> None:
    t = stored(priority={"name": "High", "rank": 1})
    a = score_ticket(t, settings(), account_id=ME, now=NOW)
    b = score_ticket(t, settings(), account_id=ME, now=NOW)
    assert a == b


def test_a_tombstone_and_a_degraded_row_score_zero_with_every_term_unknown_or_none() -> None:
    for t in (tombstone(), degraded()):
        score = score_ticket(t, settings(), account_id=ME, now=NOW)
        assert score.total == Decimal("0.00")
        for term in score.terms:
            assert term.contribution == 0
        assert {x.signal: x.state for x in score.terms}["priority"] == "unknown"


def test_a_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone"):
        score_ticket(stored(), settings(), account_id=ME, now=datetime(2026, 11, 29))


def test_non_dict_fields_do_not_raise() -> None:
    import dataclasses

    t = dataclasses.replace(stored(), fields=[1, 2])  # type: ignore[arg-type]
    assert score_ticket(t, settings(), account_id=ME, now=NOW).total == Decimal("0.00")


# -- settings ---------------------------------------------------------------------------------


def test_settings_default_matches_the_documented_defaults() -> None:
    st = ScoreSettings.default()
    assert {k: float(v) for k, v in st.weights.items()} == {
        "priority": 40,
        "sprint": 25,
        "epic": 20,
        "due": 20,
        "assignee": 10,
        "age": 5,
        "labels": 0,
        "size": 0,
    }
    assert st == ScoreSettings.from_board(board())


def test_config_numbers_convert_through_str() -> None:
    st = settings(weights={"priority": 0.1})
    assert st.weights["priority"] == Fraction(1, 10)  # Fraction(str(0.1)), not the binary value


def test_hostile_settings_are_clamped_never_raised() -> None:
    w = Weights.model_construct(
        priority=float("nan"),
        sprint=float("inf"),
        epic=-5,
        due=1e308,
        assignee=True,
        age="x",
        labels=None,
        size=7.5,
    )  # type: ignore[arg-type]
    s = Signals.model_construct(
        priority_map={"High": float("nan"), "X": 9, "Y": -1},
        priority_levels=10**9,
        sprint=None,
        label_bonus={"a": float("inf"), "b": 2},
    )
    b = Board.model_construct(weights=w, signals=s, prioritized_epics=["EP-1"])
    st = ScoreSettings.from_board(b)
    assert st.weights["priority"] == 0  # NaN
    assert st.weights["sprint"] == 1000  # +inf clamps to the bound
    assert st.weights["epic"] == 0
    assert st.weights["due"] == 1000
    assert st.weights["assignee"] == 0  # a bool is not a number
    assert st.weights["age"] == 0 and st.weights["labels"] == 0
    assert st.weights["size"] == Fraction(15, 2)
    assert st.priority_map["x"] == 1 and st.priority_map["y"] == 0 and st.priority_map["high"] == 0
    assert 2 <= st.priority_levels <= 100
    assert st.label_bonus["a"] == 1 and st.label_bonus["b"] == 1
    score_ticket(stored(labels=["a"]), st, account_id=ME, now=NOW)


# -- untrusted text ---------------------------------------------------------------------------


def test_raw_text_is_sanitized_for_display() -> None:
    evil = "Hi\x1b[31mgh‮"
    t = stored(raw={"priority": {"name": evil, "rank": None}, "epic": {"key": "EP-1\x07"}})
    out = terms(t, settings(prioritized_epics=["EP-1"]))
    for term in out.values():
        if term.raw is not None:
            assert "\x1b" not in term.raw and "\x07" not in term.raw and "‮" not in term.raw
    assert "<U+001B>" in (out["priority"].raw or "")


def test_raw_text_is_bounded() -> None:
    t = stored(raw={"priority": {"name": "x" * 100_000, "rank": None}})
    assert len(terms(t)["priority"].raw or "") <= 300


def test_random_hostile_stored_values_never_raise_and_stay_in_range() -> None:
    import random

    rng = random.Random(7)
    junk: list[Any] = [
        None,
        True,
        0,
        -1,
        10**30,
        1.5,
        math.nan,
        math.inf,
        "",
        "x" * 5000,
        "2026-11-29",
        [],
        {},
        [None],
        {"name": None},
        {"key": []},
        ["a"] * 3000,
    ]
    st = settings(prioritized_epics=["EP-1"], signals={"label_bonus": {"a": 0.5}})
    names = (
        "priority",
        "sprints",
        "epic",
        "parent",
        "due_date",
        "assignee",
        "created",
        "labels",
        "estimate",
        "incomplete",
    )
    for _ in range(300):
        raw = {n: rng.choice(junk) for n in names if rng.random() < 0.8}
        score = score_ticket(stored(raw=raw), st, account_id=rng.choice([None, ME]), now=NOW)
        assert Decimal(0) <= score.total <= Decimal(8000)
        assert all(Fraction(0) <= t.contribution <= t.weight for t in score.terms)
