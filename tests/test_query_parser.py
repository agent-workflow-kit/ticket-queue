"""Query parser: grammar, bounds, type checks, error reasons and positions."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest

from ticket_queue.exitcodes import TqError
from ticket_queue.query import (
    And,
    BoolField,
    Cmp,
    In,
    IsNull,
    Like,
    Not,
    Or,
    parse,
)
from ticket_queue.query.ast import ME


def bad(text: str, reason: str = "bad_query") -> TqError:
    with pytest.raises(TqError) as info:
        parse(text)
    err = info.value
    assert err.code == "invalid_argument"
    assert err.exit_code == 2
    assert err.reason == reason
    return err


def test_blank_query_matches_everything() -> None:
    assert parse("").where is None
    assert parse("  \n\t ").where is None


def test_precedence_not_over_and_over_or() -> None:
    q = parse("blocked OR claimed AND NOT pinned")
    assert isinstance(q.where, Or)
    first, second = q.where.items
    assert first == BoolField("blocked")
    assert isinstance(second, And)
    assert second.items == (BoolField("claimed"), Not(BoolField("pinned")))


def test_keywords_and_fields_are_case_insensitive() -> None:
    assert (
        parse("STATUS = 'Open' and Not BLOCKED").where
        == parse("status = 'Open' AND NOT blocked").where
    )


def test_and_or_chains_are_flat() -> None:
    q = parse(" AND ".join(["blocked"] * 30))
    assert isinstance(q.where, And)
    assert len(q.where.items) == 30


def test_comparison_operators_and_diamond() -> None:
    for op in ("=", "!=", "<>", "<", "<=", ">", ">="):
        node = parse(f"estimate {op} 3").where
        assert isinstance(node, Cmp)
        assert node.op == ("!=" if op == "<>" else op)


def test_string_escape_and_case() -> None:
    node = parse("title = 'it''s'").where
    assert isinstance(node, Cmp)
    assert node.value == "it's"
    assert parse("title = ''").where == Cmp("title", "=", "")


def test_backslash_is_literal_in_strings() -> None:
    assert parse(r"title = 'a\b'").where == Cmp("title", "=", "a\\b")


def test_unterminated_string() -> None:
    err = bad("title = 'abc")
    assert err.details["position"] == 8


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("1w2d", 9 * 86400),
        ("90m", 5400),
        ("12h30m", 12 * 3600 + 1800),
        ("-2d", -2 * 86400),
        ("0d", 0),
        ("1w1d1h1m", 7 * 86400 + 86400 + 3600 + 60),
    ],
)
def test_duration_literals(text: str, seconds: int) -> None:
    node = parse(f"due < {text}").where
    assert isinstance(node, Cmp)
    assert node.value == timedelta(seconds=seconds)


@pytest.mark.parametrize("lit", ["1d1w", "1d1d", "1h2h", "1m1h", "1x", "d", "1.5d", "1d2", "--2d"])
def test_bad_duration_literals(lit: str) -> None:
    bad(f"due < {lit}")


def test_number_literals() -> None:
    from decimal import Decimal

    assert parse("estimate = -3.25").where == Cmp("estimate", "=", Decimal("-3.25"))
    for lit in ("1e3", "+1", ".5", "5.", "1.2.3", "0x10", "1_0"):
        bad(f"estimate = {lit}")


def test_number_against_duration_field_and_vice_versa() -> None:
    bad("due < 3")
    bad("age > 1.5")
    bad("estimate > 3d")


def test_type_mismatches() -> None:
    bad("status = 3")
    bad("status = true")
    bad("estimate = 'x'")
    bad("blocked = 'x'")
    bad("blocked = 3")
    bad("labels = 3")
    bad("status = me")
    bad("labels = me")
    bad("estimate = me")


def test_me_only_for_assignee_and_reporter() -> None:
    assert parse("assignee = me").where == Cmp("assignee", "=", ME)
    assert parse("reporter != ME").where == Cmp("reporter", "!=", ME)
    assert parse("assignee = 'me'").where == Cmp("assignee", "=", "me")
    assert isinstance(parse("assignee IN (me, 'x')").where, In)


def test_relational_only_on_numbers_and_durations() -> None:
    for f in ("status", "labels", "blocked", "assignee", "sprint"):
        bad(f"{f} < 'x'")
    bad("text = 'x'")
    bad("text < 'x'")


def test_boolean_fields_bare_and_compared() -> None:
    assert parse("blocked").where == BoolField("blocked")
    assert parse("blocked = true").where == BoolField("blocked")
    assert parse("blocked = false").where == Not(BoolField("blocked"))
    assert parse("blocked != true").where == Not(BoolField("blocked"))
    assert parse("blocked <> false").where == BoolField("blocked")
    assert parse("NOT blocked").where == Not(BoolField("blocked"))


def test_mine_and_overdue_desugar() -> None:
    assert parse("mine").where == Cmp("assignee", "=", ME)
    assert parse("overdue").where == Cmp("due", "<", timedelta(0))
    assert parse("NOT mine").where == Not(Cmp("assignee", "=", ME))
    assert parse("mine = false").where == Not(Cmp("assignee", "=", ME))


def test_non_boolean_field_needs_an_operator() -> None:
    bad("status")
    bad("status AND blocked")
    bad("estimate")


def test_in_and_not_in() -> None:
    node = parse("key NOT IN ('A-1', 'b-2')").where
    assert node == In("key", ("A-1", "b-2"), negated=True)
    assert parse("labels in ('x')").where == In("labels", ("x",), negated=False)
    bad("key IN ()")
    bad("key IN 'a'")
    bad("key IN ('a',)")
    bad("key IN ('a' 'b')")
    bad("key IN (1)")
    bad("key IN ('a'")


def test_in_list_cap_is_50() -> None:
    ok = ", ".join(f"'k{i}'" for i in range(50))
    assert isinstance(parse(f"key IN ({ok})").where, In)
    err = bad(f"key IN ({ok}, 'k50')")
    assert "50" in err.message


def test_ticketwork_shape_19_keys_fits_the_caps() -> None:
    keys = ", ".join(f"'ABCD-{1000 + i}'" for i in range(19))
    q = f"key NOT IN ({keys})"
    assert len(q) <= 1000
    assert isinstance(parse(q).where, In)


def test_is_null() -> None:
    assert parse("due IS NULL").where == IsNull("due", negated=False)
    assert parse("assignee is not null").where == IsNull("assignee", negated=True)
    bad("due IS")
    bad("due IS 3")
    bad("text IS NULL")
    bad("mine IS NULL")


def test_like() -> None:
    node = parse("title LIKE 'a%'").where
    assert isinstance(node, Like)
    assert not node.negated
    neg = parse("title NOT LIKE 'a%'").where
    assert isinstance(neg, Like) and neg.negated
    parse("text LIKE '%x%'")
    parse("labels LIKE 'x%'")
    bad("title LIKE 3")
    bad("title LIKE status")
    bad("estimate LIKE '1%'")
    bad("blocked LIKE 'x'")


def test_like_pattern_limits() -> None:
    parse("title LIKE '" + "a" * 64 + "'")
    bad("title LIKE '" + "a" * 65 + "'")
    parse("title LIKE '%a%a%a%a'")
    bad("title LIKE '%a%a%a%a%'")
    parse(r"title LIKE '\%\%\%\%\%\%'")  # escaped percent signs are literals
    bad(r"title LIKE 'abc\'")  # trailing escape
    bad(r"title LIKE 'a\bc'")  # escape of an ordinary character


def test_like_escapes_compile() -> None:
    node = parse(r"title LIKE 'a\_b\%c\\d'").where
    assert isinstance(node, Like)
    assert [t for _, t in node.tokens] == list("a_b%c\\d")


def test_unknown_words_and_fields() -> None:
    bad("foo = 1")
    bad("status = foo")
    bad("status = 'x' ANDD blocked")
    bad("nul")


def test_leading_order_by_is_refused_until_15() -> None:
    err = bad("ORDER BY nosuch", "bad_query")
    assert "ORDER BY" in err.message


def test_syntax_errors_carry_position() -> None:
    err = bad("status = 'x' AND")
    assert err.details["position"] == 16
    err = bad("(status = 'x'")
    assert isinstance(err.details["position"], int)
    err = bad("status = 'x') ")
    assert err.details["position"] == 12
    bad("= 3")
    bad("AND blocked")
    bad("blocked AND")
    bad("blocked OR OR claimed")
    bad("status == 'x'")
    bad("status = 'x' 'y'")
    bad("()")
    bad("status = ;")
    bad("status = 'x';")
    bad("status = 'x' -- c")


def test_nesting_depth_20() -> None:
    parse("(" * 20 + "blocked" + ")" * 20)
    bad("(" * 21 + "blocked" + ")" * 21)
    parse("NOT " * 20 + "blocked")
    bad("NOT " * 21 + "blocked")
    parse("(" * 10 + "NOT " * 10 + "blocked" + ")" * 10)
    bad("(" * 10 + "NOT " * 11 + "blocked" + ")" * 10)


def test_not_in_and_not_like_do_not_count_toward_nesting() -> None:
    parse("(" * 20 + "key NOT IN ('a') AND title NOT LIKE 'x'" + ")" * 20)


def test_condition_cap_is_50() -> None:
    parse(" AND ".join(["blocked"] * 50))
    bad(" AND ".join(["blocked"] * 51))
    parse(" OR ".join(["key NOT IN ('a')"] * 50))


def test_word_and_string_cap_200() -> None:
    parse("title = '" + "a" * 200 + "'")
    bad("title = '" + "a" * 201 + "'")
    bad("a" * 201 + " = 1")


def test_length_cap_1000() -> None:
    q = "blocked" + " " * 993
    assert len(q) == 1000
    parse(q)
    err = bad(q + " ")
    assert "1000" in err.message


def test_non_string_is_refused() -> None:
    with pytest.raises(TqError):
        parse(None)  # type: ignore[arg-type]
    with pytest.raises(TqError):
        parse(b"blocked")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "ch",
    [
        "\x00",
        "\x01",
        "\x07",
        "\x1b",
        "\x7f",
        "\x85",
        " ",
        " ",
        "‮",  # bidi override
        "⁦",  # bidi isolate
        "​",  # zero width space
        "﻿",
        "\udc80",  # lone surrogate (argv surrogateescape)
        "\ud800",
    ],
)
def test_control_and_format_characters_refused_everywhere(ch: str) -> None:
    bad(f"blocked{ch}")
    bad(f"title = 'a{ch}b'")
    bad(f"title {ch}= 'a'")
    bad(f"{ch}blocked")


def test_whitespace_controls_outside_strings_are_separators() -> None:
    assert parse("blocked\nAND\tclaimed\r\n").where == parse("blocked AND claimed").where


def test_whitespace_controls_inside_strings_refused() -> None:
    for ch in ("\n", "\t", "\r"):
        bad(f"title = 'a{ch}b'")


def test_non_ascii_words_refused_but_non_ascii_strings_allowed() -> None:
    bad("statüs = 'x'")
    bad("K = 1")  # Kelvin sign must not fold to k
    bad("１ = 1")  # full-width digit
    bad("estimate = ١")  # Arabic-indic digit
    assert parse("title = 'é中\U0001f600'").where == Cmp("title", "=", "é中\U0001f600")
    bad("title = ’x’")  # curly quotes are not string delimiters


def test_error_messages_never_echo_unbounded_input() -> None:
    err = bad("title = 'x' AND " + "z" * 150)
    assert len(err.message) < 300
    err = bad("zz\x1b[31m" * 2 + " = 1")
    assert "\x1b" not in err.message
    err = bad("‮")
    assert "‮" not in err.message
    assert "U+202E" in err.message


def test_snippet_quotes_only_printable_ascii() -> None:
    err = bad("titl\u00e9 = 'x'")  # a precomposed letter is refused as a word character
    assert "\u00e9" not in err.message
    err = bad("title\u0301 = 'x'")  # a combining mark is never echoed raw
    assert "\u0301" not in err.message
    assert "<U+0301>" in err.message
    assert all(" " <= c <= "~" for c in err.message)


def test_error_messages_are_single_line_and_sanitized() -> None:
    err = bad("title = 'a\nb'")
    assert "\n" not in err.message


def test_oversized_input_rejected_fast() -> None:
    start = time.monotonic()
    for text in ("a" * 1_000_000, "(" * 1_000_000, "'" * 1_000_000, "NOT " * 250_000):
        bad(text)
    assert time.monotonic() - start < 1.0


def test_adversarial_at_cap_is_linear() -> None:
    start = time.monotonic()
    for text in (
        "(" * 999,
        "NOT " * 249 + "x",
        "'" * 1000,
        "title LIKE '" + "%" * 987,
        "key IN (" + "'a'," * 249,
        "1" * 1000,
        "title = '" + "''" * 495,
        "0" * 500 + "d" + "1" * 400,
        ("blocked OR " * 91)[:1000],
    ):
        try:
            parse(text)
        except TqError:
            pass
    assert time.monotonic() - start < 1.0


def test_quoted_doubled_quote_run_at_cap() -> None:
    node = parse("title = '" + "''" * 98 + "'").where
    assert isinstance(node, Cmp)
    assert node.value == "'" * 98


def test_order_by_is_parsed_by_issue_15() -> None:
    err = bad("blocked ORDER BY score")
    assert "ORDER BY" in err.message
    assert err.details["position"] == 8


def test_digit_runs_are_capped() -> None:
    bad("estimate = " + "9" * 40)
    bad("due < " + "9" * 7 + "d")
    parse("due < " + "9" * 6 + "d")


def test_errors_validate_as_error_envelopes() -> None:
    from tests.helpers import validate_against
    from ticket_queue.exitcodes import envelope

    for text in ("status =", "(" * 21, "title LIKE 3", "x" * 1001, "a\x00"):
        validate_against("cli/error.json", envelope(bad(text)))


def test_fuzz_parse_only_raises_tqerror_and_evaluates_cleanly() -> None:
    import random

    from tests.queryhelpers import FakeTicket
    from ticket_queue.query import evaluate

    rng = random.Random(2024)
    pieces = [
        "(", ")", ",", "'", "''", " ", "AND", "OR", "NOT", "IN", "IS", "NULL", "LIKE", "me",
        "true", "false", "=", "!=", "<>", "<", "<=", ">", ">=", "status", "labels", "text",
        "due", "estimate", "blocked", "mine", "key", "'a%'", "'x'", "3", "-2d", "1w2d", "1.5",
        "ORDER", "BY", "\\", "%", "_", "é", "-", ".",
    ]  # fmt: skip
    ticket = FakeTicket(status="x", labels=frozenset({"a"}), key="K-1")
    parsed = 0
    for _ in range(3000):
        text = " ".join(rng.choice(pieces) for _ in range(rng.randint(0, 14)))
        try:
            q = parse(text)
        except TqError as e:
            assert e.exit_code == 2
            continue
        parsed += 1
        evaluate(q, ticket)
    assert parsed > 50
