"""Query evaluation: three-valued logic, absent versus unknown, durations, me, LIKE, budget."""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

import pytest

from tests.queryhelpers import FakeTicket
from ticket_queue.exitcodes import TqError
from ticket_queue.query import (
    LIKE_BUDGET,
    UNKNOWN,
    Budget,
    evaluate,
    like_match,
    matches,
    parse,
)
from ticket_queue.query.ast import compile_like


def ev(text: str, ticket: FakeTicket) -> bool | None:
    return evaluate(parse(text), ticket)


T = FakeTicket(
    key="AB-1",
    title="Fix the Parser",
    status="In Progress",
    assignee="Ada Lovelace",
    labels=frozenset({"Backend", "urgent"}),
    sprint=frozenset({"Sprint 4"}),
    estimate=3,
    due=timedelta(days=2),
    age=timedelta(days=10, hours=3),
    blocked=True,
    me={"assignee": True, "reporter": False},
)


# ---- corpus: at least 15 expressions with their expected value ----
CORPUS: list[tuple[str, bool | None]] = [
    ("status = 'in progress'", True),
    ("status != 'in progress'", False),
    ("status = 'done'", False),
    ("STATUS <> 'done'", True),
    ("labels = 'BACKEND'", True),
    ("labels != 'backend'", False),
    ("labels IN ('x', 'URGENT')", True),
    ("labels NOT IN ('x', 'y')", True),
    ("labels LIKE 'back%'", True),
    ("labels NOT LIKE 'back%'", False),
    ("text LIKE '%parser%'", True),
    ("text LIKE 'ab-%'", True),
    ("text LIKE '%urgent'", True),
    ("text LIKE '%nothing%'", False),
    ("title LIKE 'fix _he%'", True),
    ("title LIKE 'FIX THE PARSER'", True),
    ("sprint = 'sprint 4'", True),
    ("sprint != 'sprint 4'", False),
    ("estimate >= 3 AND estimate < 4", True),
    ("estimate = 3.0", True),
    ("due < 7d", True),
    ("due < 1d", False),
    ("due >= 2d", True),
    ("due = 48h", True),
    ("due > -1w", True),
    ("age > 10d", True),
    ("age < 10d3h", False),
    ("age = 10d3h", True),
    ("assignee = me", True),
    ("assignee != me", False),
    ("assignee = 'me'", False),
    ("assignee = 'ada lovelace'", True),
    ("reporter = me", False),
    ("mine", True),
    ("NOT mine", False),
    ("blocked AND mine", True),
    ("NOT blocked OR claimed", False),
    ("blocked = false", False),
    ("overdue", False),
    ("claimed OR pinned", False),
    ("key NOT IN ('ab-1')", False),
    ("key NOT IN ('AB-2', 'AB-3')", True),
    ("epic IS NULL", True),
    ("epic IS NOT NULL", False),
    ("epic = 'E-1'", False),
    ("epic != 'E-1'", True),
    ("(blocked OR claimed) AND NOT (estimate > 5)", True),
    ("", True),
]


@pytest.mark.parametrize(("text", "expected"), CORPUS)
def test_corpus(text: str, expected: bool | None) -> None:
    assert ev(text, T) is expected


def test_corpus_has_at_least_15_expressions() -> None:
    assert len(CORPUS) >= 15


def test_matches_requires_true() -> None:
    unk = FakeTicket(status=UNKNOWN)
    assert matches(parse("status = 'x'"), unk) is False
    assert matches(parse("NOT status = 'x'"), unk) is False
    assert matches(parse(""), unk) is True


# ---- three-valued logic ----
UNK = FakeTicket(status=UNKNOWN, labels=UNKNOWN, estimate=UNKNOWN, due=UNKNOWN, title=UNKNOWN)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("status = 'x'", None),
        ("status != 'x'", None),
        ("NOT status = 'x'", None),
        ("status = 'x' AND blocked", False),  # blocked is False for the default fake
        ("status = 'x' AND NOT blocked", None),
        ("status = 'x' OR NOT blocked", True),
        ("status = 'x' OR blocked", None),
        ("NOT (status = 'x' AND blocked)", True),
        ("status IS NULL", True),
        ("status IS NOT NULL", False),
        ("labels IS NULL", True),
        ("labels = 'a'", None),
        ("labels != 'a'", None),
        ("labels IN ('a')", None),
        ("labels NOT IN ('a')", None),
        ("labels LIKE 'a%'", None),
        ("NOT labels LIKE 'a%'", None),
        ("labels NOT LIKE 'a%'", None),
        ("estimate < 3", None),
        ("due < 1d", None),
        ("due IS NULL", True),
        ("overdue", None),
        ("text LIKE 'a%'", None),
    ],
)
def test_unknown_values(text: str, expected: bool | None) -> None:
    assert ev(text, UNK) is expected


def test_text_like_true_beats_unknown_and_unknown_beats_false() -> None:
    t = FakeTicket(key="AB-1", title=UNKNOWN, labels=frozenset({"a"}))
    assert ev("text LIKE 'ab%'", t) is True
    assert ev("text LIKE 'zz%'", t) is None
    t2 = FakeTicket(key="AB-1", title="x", labels=frozenset({"a"}))
    assert ev("text LIKE 'zz%'", t2) is False


def test_known_absent_values() -> None:
    t = FakeTicket()
    assert ev("assignee = 'x'", t) is False
    assert ev("assignee != 'x'", t) is True
    assert ev("assignee IS NULL", t) is True
    assert ev("due < 1d", t) is False
    assert ev("due >= 1d", t) is False
    assert ev("due IS NULL", t) is True
    assert ev("estimate != 1", t) is True
    assert ev("labels IS NULL", t) is True
    assert ev("labels != 'x'", t) is True
    assert ev("sprint IS NULL", t) is True
    assert ev("sprint != 'x'", t) is True
    assert ev("epic = 'x'", t) is False
    assert ev("assignee LIKE '%'", t) is False
    assert ev("assignee NOT LIKE '%'", t) is True


def test_position_of_ineligible_ticket() -> None:
    t = FakeTicket()  # position absent
    assert ev("position < 5", t) is False
    assert ev("position IS NULL", t) is True
    assert ev("position IS NOT NULL", t) is False


def test_nonempty_set_is_not_null() -> None:
    assert ev("labels IS NULL", T) is False
    assert ev("sprint IS NOT NULL", T) is True


def test_me_cases() -> None:
    assert ev("assignee = me", FakeTicket(me={"assignee": None})) is None
    assert ev("assignee != me", FakeTicket(me={"assignee": None})) is None
    assert ev("mine", FakeTicket(me={"assignee": None})) is None
    assert ev("assignee = me", FakeTicket(me={"assignee": False})) is False
    assert ev("assignee != me", FakeTicket(me={"assignee": False})) is True
    t = FakeTicket(assignee="Bob", me={"assignee": False})
    assert ev("assignee IN (me, 'bob')", t) is True
    t = FakeTicket(assignee="Bob", me={"assignee": None})
    assert ev("assignee IN (me, 'carol')", t) is None
    assert ev("assignee IN (me, 'bob')", t) is True
    assert ev("reporter = me", FakeTicket(me={"reporter": True})) is True


def test_in_with_unknown_member_semantics() -> None:
    t = FakeTicket(key="AB-1")
    assert ev("key IN ('AB-1', 'AB-2')", t) is True
    assert ev("key NOT IN ('AB-1')", t) is False


# ---- ASCII case folding only ----
def test_ascii_case_insensitive_only() -> None:
    t = FakeTicket(title="Straße İstanbul ÉCOLE")
    assert ev("title = 'STRASSE İSTANBUL ÉCOLE'", t) is False
    assert ev("title = 'STRAßE İstanbul ÉCOLE'", t) is True  # only ASCII letters fold
    assert ev("title = 'STRAßE İSTANBUL ÉCOLE'", t) is True
    assert ev("title = 'Straße İstanbul école'", t) is False  # É is not folded to é
    k = FakeTicket(title="K")
    assert ev("title = 'k'", k) is True
    assert ev("title = 'K'", k) is False  # Kelvin sign is not K


def test_compared_text_is_first_512_chars() -> None:
    t = FakeTicket(title="a" * 600)
    assert ev("title LIKE '" + "a" * 60 + "'", t) is False  # whole-string match needs 60 chars
    t2 = FakeTicket(title="a" * 512 + "b")
    assert ev("title LIKE '%a'", t2) is True  # the b is beyond 512
    assert ev("title LIKE '%b'", t2) is False


# ---- LIKE matcher ----
def lm(pattern: str, text: str) -> bool:
    toks = compile_like(pattern)
    return like_match(text.lower(), toks, Budget())


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        ("abc", "abc", True),
        ("abc", "abcd", False),
        ("a%", "a", True),
        ("%", "", True),
        ("%", "anything", True),
        ("_", "", False),
        ("_", "a", True),
        ("_", "ab", False),
        ("a_c", "abc", True),
        ("%b%", "abc", True),
        ("%b", "abc", False),
        ("a%c%e", "abcde", True),
        ("a%c%e", "abde", False),
        ("%a%a%a%", "aaa", True),
        ("%a%a%a%", "aa", False),
        (r"100\%", "100%", True),
        (r"100\%", "1000", False),
        (r"a\_b", "a_b", True),
        (r"a\_b", "axb", False),
        (r"a\\b", "a\\b", True),
        ("", "", True),
        ("", "a", False),
        ("%%", "x", True),
        ("é_", "éa", True),
        ("_", "\U0001f600", True),
    ],
)
def test_like_cases(pattern: str, text: str, expected: bool) -> None:
    assert lm(pattern, text) is expected


def test_like_pattern_with_regex_metacharacters_is_literal() -> None:
    assert lm("a.c", "a.c") is True
    assert lm("a.c", "abc") is False
    assert lm("(a+)+$", "(a+)+$") is True
    assert lm("[a-z]*", "[a-z]*") is True


WORST = "%" + "a" * 62 + "b"  # 63 pattern characters: about 63 comparisons per text position


def test_like_worst_case_backtracking_is_bounded() -> None:
    toks = compile_like(WORST)
    b = Budget()
    assert like_match("a" * 512, toks, b) is False
    assert 10_000 < b.used <= LIKE_BUDGET


# ---- budget ----
def test_budget_exhaustion_is_too_expensive() -> None:
    q = parse(" OR ".join([f"title LIKE '{WORST}'"] * 10))
    t = FakeTicket(title="a" * 512)
    with pytest.raises(TqError) as info:
        evaluate(q, t)
    assert info.value.exit_code == 2
    assert info.value.code == "invalid_argument"
    assert info.value.reason == "too_expensive"


def test_budget_is_per_row_and_summed_over_like_conditions() -> None:
    q = parse(" OR ".join([f"title LIKE '{WORST}'"] * 10))
    cheap = FakeTicket(title="abc")
    assert evaluate(q, cheap) is False
    expensive = FakeTicket(title="a" * 512)
    with pytest.raises(TqError):
        evaluate(q, expensive)
    assert evaluate(q, cheap) is False  # the next row starts with a fresh budget


def _assert_budget_exact(q: Any, t: FakeTicket, limit: int) -> None:
    """Compare a limited run with an unlimited one: the budget trips exactly when it is spent."""
    probe = Budget(limit=10**9)
    evaluate(q, t, probe)  # an independent count of the steps this row really needs
    needed = probe.used
    budget = Budget(limit=limit)
    if needed <= limit:
        evaluate(q, t, budget)
        assert budget.used == needed
    else:
        with pytest.raises(TqError) as info:
            evaluate(q, t, budget)
        assert info.value.reason == "too_expensive"
        assert budget.used == limit  # exhausted: one more step would have gone over


def test_budget_never_exceeded_property() -> None:
    rng = random.Random(1234)
    alphabet = "ab%_\\"
    for _ in range(400):
        pat = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24)))
        try:
            q = parse("title LIKE '" + pat.replace("'", "''") + "'")
        except TqError:
            continue
        text = "".join(rng.choice("ab") for _ in range(rng.randint(0, 600)))
        t = FakeTicket(title=text, labels=frozenset(text[i : i + 5] for i in range(0, 40, 5)))
        _assert_budget_exact(q, t, rng.choice([10, 1000, LIKE_BUDGET]))


def test_budget_never_exceeded_with_many_conditions() -> None:
    rng = random.Random(99)
    for _ in range(50):
        conds = []
        for _ in range(rng.randint(1, 25)):
            pat = "".join(rng.choice("a_b") for _ in range(8))
            pos = rng.sample(range(9), 3)
            for p in sorted(pos, reverse=True):
                pat = pat[:p] + "%" + pat[p:]
            conds.append(f"text LIKE '{pat}'")
        q = parse((" OR " if rng.random() < 0.5 else " AND ").join(conds))
        t = FakeTicket(
            title="a" * rng.randint(0, 600),
            key="a" * 30,
            labels=frozenset("a" * n for n in range(1, 40)),
        )
        _assert_budget_exact(q, t, rng.choice([1000, 20_000, LIKE_BUDGET]))


# ---- accessor contract ----
def test_short_circuit_avoids_reading_fields() -> None:
    t = FakeTicket(blocked=False)
    assert ev("blocked AND status = 'x'", t) is False
    assert "status" not in t.asked


def test_wrong_accessor_types_raise_type_error() -> None:
    bad_values: list[tuple[str, Any]] = [
        ("status = 'x'", 3),
        ("estimate < 1", "x"),
        ("due < 1d", 3),
        ("labels = 'x'", "x"),
    ]
    for text, value in bad_values:
        field = text.split()[0]
        with pytest.raises(TypeError):
            ev(text, FakeTicket(**{field: value}))


def test_numbers_exact_and_nan_unknown() -> None:
    assert ev("estimate = 0.1", FakeTicket(estimate=0.1)) is True
    assert ev("estimate < 0.3", FakeTicket(estimate=0.1 + 0.2)) is False  # 0.30000000000000004
    assert ev("estimate < 1", FakeTicket(estimate=float("nan"))) is None
    assert ev("estimate < 1", FakeTicket(estimate=float("inf"))) is None
    with pytest.raises(TypeError):
        ev("estimate > 0", FakeTicket(estimate=True))


def test_boolean_unknown_and_absent() -> None:
    assert ev("blocked", FakeTicket(blocked=UNKNOWN)) is None
    assert ev("NOT blocked", FakeTicket(blocked=UNKNOWN)) is None
    assert ev("blocked IS NULL", FakeTicket(blocked=UNKNOWN)) is True
    assert ev("eligible", FakeTicket(eligible=True)) is True


_BOOL_FIELDS = ("pointed", "blocked", "claimed", "pinned", "skipped", "eligible")


@pytest.mark.parametrize("field", _BOOL_FIELDS)
@pytest.mark.parametrize(
    ("value", "is_null"), [(True, False), (False, False), (None, False), (UNKNOWN, True)]
)
def test_bool_is_null_is_true_only_for_unknown(field: str, value: Any, is_null: bool) -> None:
    t = FakeTicket(**{field: value})
    assert ev(f"{field} IS NULL", t) is is_null
    assert ev(f"{field} IS NOT NULL", t) is (not is_null)


def test_deep_nesting_at_cap_evaluates() -> None:
    q = parse("(" * 20 + "blocked" + ")" * 20)
    assert evaluate(q, FakeTicket(blocked=True)) is True
    q = parse("NOT " * 20 + "blocked")
    assert evaluate(q, FakeTicket(blocked=True)) is True


def test_hostile_pattern_text_in_values_is_inert() -> None:
    t = FakeTicket(title="'; DROP TABLE tickets; --")
    assert ev("title = ''';DROP TABLE tickets; --'", t) is False
    assert ev("title = '''; DROP TABLE tickets; --'", t) is True
    assert ev("title LIKE '%drop%'", t) is True


def test_too_expensive_validates_as_error_envelope() -> None:
    from tests.helpers import validate_against
    from ticket_queue.exitcodes import envelope

    q = parse(" OR ".join([f"title LIKE '{WORST}'"] * 10))
    with pytest.raises(TqError) as info:
        evaluate(q, FakeTicket(title="a" * 512))
    validate_against("cli/error.json", envelope(info.value))
