"""ORDER BY: parsing, sort keys per field type, null placement, ties and the named order."""

from __future__ import annotations

import random
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from tests.queryhelpers import FakeTicket
from ticket_queue.exitcodes import TqError
from ticket_queue.query import (
    UNKNOWN,
    OrderKey,
    Query,
    effective_order,
    join,
    order_by_allowed,
    parse,
    sort_tickets,
)


def bad(text: str, reason: str = "bad_query") -> TqError:
    with pytest.raises(TqError) as info:
        parse(text)
    err = info.value
    assert err.code == "invalid_argument"
    assert err.exit_code == 2
    assert err.reason == reason
    return err


def order(text: str, rows: list[dict[str, Any]]) -> list[str]:
    """Sort rows (each has ``id``) with the query; ids come back in order."""
    q = parse(text)
    items = [(r["id"], FakeTicket(**{k: v for k, v in r.items() if k != "id"})) for r in rows]
    out = sort_tickets(items, q, fields=lambda it: it[1], ident=lambda it: ("s", it[0]))
    return [i for i, _ in out]


# -- parsing --
def test_parse_keys_and_directions() -> None:
    q = parse("status = 'a' ORDER BY score DESC, key, due asc")
    assert q.order_by == (OrderKey("score", True), OrderKey("key", False), OrderKey("due", False))
    assert q.where is not None


def test_order_by_alone_and_case_insensitive() -> None:
    q = parse("order by Score desc")
    assert q.where is None
    assert q.order_by == (OrderKey("score", True),)


def test_no_order_by_is_empty() -> None:
    assert parse("blocked").order_by == ()


def test_nine_keys_refused_eight_fine() -> None:
    names = ["key", "project", "title", "status", "score", "age", "due", "estimate", "position"]
    parse("ORDER BY " + ", ".join(names[:8]))
    err = bad("ORDER BY " + ", ".join(names))
    assert err.details["position"] == len("ORDER BY " + ", ".join(names[:8]) + ", ")


def test_unknown_key_is_unknown_field() -> None:
    err = bad("ORDER BY nosuch", "unknown_field")
    assert err.details["position"] == 9
    bad("score = 1 ORDER BY score, bogus", "unknown_field")
    for word in ("desc", "asc", "true", "false", "and", "or", "not", "me", "by", "null"):
        bad(f"ORDER BY {word}", "unknown_field")  # a keyword is not a field
    err = bad("ORDER BY " + "x" * 150, "unknown_field")
    assert len(err.message) < 200 and err.message.isascii()
    err = bad("ORDER BY é", "bad_query")  # lexer refuses non-word characters


def test_not_orderable_fields() -> None:
    for name in ("labels", "claim_label", "text", "sprint"):
        err = bad(f"ORDER BY {name}")
        assert err.details["position"] == 9


def test_repeated_key_refused() -> None:
    err = bad("ORDER BY score, key, SCORE DESC")
    assert err.details["position"] == 21


def test_syntax_errors_after_order() -> None:
    bad("ORDER")
    bad("ORDER score")
    bad("ORDER BY")
    bad("ORDER BY score,")
    bad("ORDER BY ,")
    bad("ORDER BY 3")
    bad("ORDER BY 'score'")
    bad("ORDER BY score DESC DESC")
    bad("ORDER BY score ASC DESC")
    bad("ORDER BY score blocked")
    bad("ORDER BY score AND blocked")
    bad("ORDER BY score ORDER BY key")
    bad("ORDER BY (score)")
    bad("blocked ORDER BY score WHERE blocked")
    bad("status = 'x' ORDER")


def test_order_inside_where_is_not_a_field() -> None:
    bad("ORDER = 1")
    bad("(ORDER BY score)")


def test_order_by_text_cap_still_applies() -> None:
    bad("ORDER BY score" + " " * 1000)
    bad("ORDER BY score\x00")


def test_mine_and_overdue_are_orderable_keys() -> None:
    q = parse("ORDER BY mine DESC, overdue")
    assert [k.field for k in q.order_by] == ["mine", "overdue"]


# -- the caller rules --
def test_order_by_allowed_and_refused() -> None:
    order_by_allowed(parse("blocked"))
    with pytest.raises(TqError) as info:
        order_by_allowed(parse("blocked ORDER BY score"))
    assert info.value.code == "invalid_argument"
    assert info.value.reason == "order_by_not_allowed"


def test_effective_order_defaults_to_position() -> None:
    assert effective_order(parse("blocked")) == (OrderKey("position", False),)
    q = parse("ORDER BY key DESC")
    assert effective_order(q) == (OrderKey("key", True),)


def test_join_combines_where_and_takes_order_from_one_side() -> None:
    a, b = parse("status = 'x'"), parse("blocked ORDER BY score")
    j = join(a, b)
    assert j.where is not None and j.order_by == (OrderKey("score", False),)
    assert join(parse(""), a).where == a.where
    assert join(a, parse("")).where == a.where
    assert join(parse(""), parse("")).where is None
    # the later query's ORDER BY wins; else the earlier one's stays
    assert join(parse("ORDER BY key"), parse("ORDER BY score")).order_by == (OrderKey("score"),)
    assert join(parse("ORDER BY key"), parse("blocked")).order_by == (OrderKey("key"),)


def test_join_of_two_max_size_queries_does_not_raise() -> None:
    big = " AND ".join(f"score > {i}" for i in range(50))
    a, b = parse(big), parse(big)
    assert join(a, b).where is not None


# -- sorting --
def test_default_order_is_position_then_site_key() -> None:
    rows = [
        {"id": "c", "position": 3},
        {"id": "a", "position": None},
        {"id": "b", "position": 1},
        {"id": "d", "position": UNKNOWN},
    ]
    assert order("", rows) == ["b", "c", "a", "d"]  # absent and unknown last, ties by ident


def test_numbers_by_value_across_int_float_decimal() -> None:
    rows = [
        {"id": "a", "score": Decimal("2.5")},
        {"id": "b", "score": 2},
        {"id": "c", "score": 10.0},
        {"id": "d", "score": 2.25},
    ]
    assert order("ORDER BY score", rows) == ["b", "d", "a", "c"]
    assert order("ORDER BY score DESC", rows) == ["c", "a", "d", "b"]


def test_nan_and_inf_floats_are_unknown_and_last_both_ways() -> None:
    rows = [
        {"id": "a", "score": float("nan")},
        {"id": "b", "score": 1},
        {"id": "c", "score": float("inf")},
        {"id": "d", "score": 2},
    ]
    assert order("ORDER BY score", rows) == ["b", "d", "a", "c"]
    assert order("ORDER BY score DESC", rows) == ["d", "b", "a", "c"]


def test_null_and_unknown_last_in_both_directions() -> None:
    rows = [
        {"id": "a", "due": None},
        {"id": "b", "due": timedelta(days=-2)},
        {"id": "c", "due": UNKNOWN},
        {"id": "d", "due": timedelta(days=5)},
    ]
    assert order("ORDER BY due", rows) == ["b", "d", "a", "c"]
    assert order("ORDER BY due DESC", rows) == ["d", "b", "a", "c"]


def test_text_is_ascii_case_insensitive() -> None:
    rows = [
        {"id": "1", "title": "banana"},
        {"id": "2", "title": "Apple"},
        {"id": "3", "title": "apple"},
        {"id": "4", "title": "Cherry"},
        {"id": "5", "title": None},
        {"id": "6", "title": UNKNOWN},
    ]
    # Apple and apple tie, so ident decides
    assert order("ORDER BY title", rows) == ["2", "3", "1", "4", "5", "6"]
    assert order("ORDER BY title DESC", rows) == ["4", "1", "2", "3", "5", "6"]


def test_text_non_ascii_not_folded_and_compared_by_code_point() -> None:
    rows = [{"id": "a", "title": "É"}, {"id": "b", "title": "é"}, {"id": "c", "title": "z"}]
    assert order("ORDER BY title", rows) == ["c", "a", "b"]


def test_text_cut_to_512_characters() -> None:
    rows = [
        {"id": "b", "title": "x" * 512 + "b"},
        {"id": "a", "title": "x" * 512 + "z"},
    ]
    assert order("ORDER BY title", rows) == ["a", "b"]  # equal after the cut: ident decides


def test_booleans_false_before_true_and_unknown_last() -> None:
    rows = [
        {"id": "a", "blocked": True},
        {"id": "b", "blocked": False},
        {"id": "c", "blocked": UNKNOWN},
        {"id": "d", "blocked": None},  # a known value reading as false
    ]
    assert order("ORDER BY blocked", rows) == ["b", "d", "a", "c"]
    assert order("ORDER BY blocked DESC", rows) == ["a", "b", "d", "c"]


def test_mine_sorts_by_is_me_with_unknown_last() -> None:
    items = [
        ("a", FakeTicket(me={"assignee": True})),
        ("b", FakeTicket(me={"assignee": False})),
        ("c", FakeTicket(me={"assignee": None})),
    ]
    q = parse("ORDER BY mine")
    out = sort_tickets(items, q, fields=lambda it: it[1], ident=lambda it: ("s", it[0]))
    assert [i for i, _ in out] == ["b", "a", "c"]


def test_overdue_sorts_by_due_before_zero() -> None:
    rows = [
        {"id": "a", "due": timedelta(days=1)},
        {"id": "b", "due": timedelta(days=-1)},
        {"id": "c", "due": None},
        {"id": "d", "due": UNKNOWN},
    ]
    assert order("ORDER BY overdue", rows) == ["a", "c", "b", "d"]


def test_multiple_keys_mixed_directions_and_final_ident_tie() -> None:
    rows = [
        {"id": "e", "status": "open", "score": 1},
        {"id": "d", "status": "open", "score": 5},
        {"id": "c", "status": "done", "score": 5},
        {"id": "b", "status": "open", "score": 5},
        {"id": "a", "status": "done", "score": 5},
    ]
    assert order("ORDER BY status, score DESC", rows) == ["a", "c", "b", "d", "e"]
    # the ident tie ascends even when every user key is DESC
    assert order("ORDER BY status DESC, score DESC", rows) == ["b", "d", "e", "a", "c"]


def test_ident_tuple_site_then_key() -> None:
    q = parse("ORDER BY score")
    items = [("s2", "A-1"), ("s1", "B-2"), ("s1", "A-9")]
    out = sort_tickets(items, q, fields=lambda _: FakeTicket(score=1), ident=lambda it: it)
    assert out == [("s1", "A-9"), ("s1", "B-2"), ("s2", "A-1")]


def test_ident_key_sorts_project_then_numeric_suffix() -> None:
    q = parse("ORDER BY score")
    keys = ["A-10", "A-2", "TJ-10", "TJ-9", "A-1", "B-3", "NOSUFFIX", "X-"]
    items = [("s", k) for k in keys]
    out = sort_tickets(items, q, fields=lambda _: FakeTicket(score=1), ident=lambda it: it)
    assert [k for _, k in out] == ["A-1", "A-2", "A-10", "B-3", "NOSUFFIX", "TJ-9", "TJ-10", "X-"]


def test_ident_key_with_huge_numeric_suffix_does_not_raise() -> None:
    q = parse("ORDER BY score")
    huge = "A-" + "9" * 5000
    keys = [huge, "A-10", "A-2", "A-" + "9" * 4999]
    items = [("s", k) for k in keys]
    out = sort_tickets(items, q, fields=lambda _: FakeTicket(score=1), ident=lambda it: it)
    again = sort_tickets(items[::-1], q, fields=lambda _: FakeTicket(score=1), ident=lambda it: it)
    assert out == again
    assert [k for _, k in out if len(k) < 10] == ["A-2", "A-10"]


def test_hand_built_query_with_bad_key_is_a_value_error() -> None:
    for name in ("nope", "sprint", "labels"):
        q = Query(None, (OrderKey(name),))
        with pytest.raises(ValueError, match=name):
            sort_tickets([1], q, fields=lambda _: FakeTicket(), ident=lambda _: ("s", "k"))


def test_sort_is_deterministic_regardless_of_input_order() -> None:
    rng = random.Random(7)
    rows = [
        {"id": f"k{i:02d}", "score": rng.choice([None, 1, 2, UNKNOWN]), "title": rng.choice("ab")}
        for i in range(40)
    ]
    first = order("ORDER BY score DESC, title", rows)
    for _ in range(5):
        rng.shuffle(rows)
        assert order("ORDER BY score DESC, title", rows) == first


def test_empty_and_single_input() -> None:
    q = parse("ORDER BY score")
    assert sort_tickets([], q, fields=lambda _: FakeTicket(), ident=lambda _: ("s", "k")) == []


def test_accessor_reads_only_the_key_fields() -> None:
    t = FakeTicket(score=1)
    sort_tickets(
        [t], parse("blocked ORDER BY score"), fields=lambda x: x, ident=lambda _: ("s", "k")
    )
    assert t.asked == ["score"]


def test_wrong_value_type_is_a_programming_error() -> None:
    q = parse("ORDER BY score")
    with pytest.raises(TypeError):
        sort_tickets([1, 2], q, fields=lambda _: FakeTicket(score="x"), ident=lambda _: ("s", "k"))


def test_fuzz_parse_sort_only_raises_tqerror() -> None:
    rng = random.Random(15)
    pieces = [
        "ORDER", "BY", "ASC", "DESC", ",", "score", "key", "due", "labels", "text", "sprint",
        "mine", "blocked", "position", "nosuch", "(", ")", "'x'", "3", "-2d", "AND", "NOT", "=",
        "title", "estimate", "overdue", "é", "\x00",
    ]  # fmt: skip
    rows = [
        FakeTicket(score=1, title="a", due=timedelta(days=1), blocked=True),
        FakeTicket(score=None, title=UNKNOWN, due=None),
        FakeTicket(score=3.5, title="B", position=2),
    ]
    parsed = 0
    for _ in range(1500):
        text = " ".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        try:
            q = parse(text)
        except TqError as e:
            assert e.exit_code == 2
            continue
        parsed += 1
        sort_tickets(rows, q, fields=lambda t: t, ident=lambda _: ("s", "k"))
    assert parsed > 50
