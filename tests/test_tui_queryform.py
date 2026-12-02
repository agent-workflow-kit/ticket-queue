"""The query panel's form and query line stay in sync (issue #39)."""

from __future__ import annotations

import pytest

from ticket_queue.exitcodes import TqError
from ticket_queue.query import parse
from ticket_queue.tui import queryform
from ticket_queue.tui.queryform import Form


def test_an_empty_form_is_the_empty_query() -> None:
    assert queryform.to_text(Form()) == ""


def test_a_form_writes_a_query_that_parses_and_reads_back_the_same() -> None:
    form = Form(
        text="login",
        project="AB",
        status="In Progress",
        assignee="Ann O'Neil",
        label="x",
        sprint="S 1",
        flags=frozenset({"mine", "blocked", "overdue"}),
        order="score",
        desc=True,
    )
    text = queryform.to_text(form)
    parse(text)  # the line is always a valid query
    assert queryform.from_text(text) == form


def test_quotes_and_like_wildcards_in_the_text_field_are_escaped() -> None:
    form = Form(text="100%_done\\ 'x'")
    text = queryform.to_text(form)
    assert queryform.from_text(text) == form
    parse(text)


def test_a_query_the_form_cannot_show_has_no_form() -> None:
    for text in (
        "mine OR blocked",
        "NOT blocked",
        "score > 3",
        "status IN ('a','b')",
        "status = 'a' AND status = 'b'",
        "ORDER BY score, key",
        "due < 7d",
    ):
        assert queryform.from_text(text) is None, text


def test_the_empty_text_and_a_lone_order_by_have_forms() -> None:
    assert queryform.from_text("") == Form()
    assert queryform.from_text("ORDER BY age DESC") == Form(order="age", desc=True)


def test_a_bad_query_text_has_no_form_and_is_not_raised_from_here() -> None:
    assert queryform.from_text("status =") is None


def test_flags_are_written_in_a_fixed_order() -> None:
    a = queryform.to_text(Form(flags=frozenset({"overdue", "mine", "claimed"})))
    b = queryform.to_text(Form(flags=frozenset({"claimed", "mine", "overdue"})))
    assert a == b == "mine AND claimed AND overdue"


@pytest.mark.parametrize("name", sorted(queryform.PRESETS))
def test_every_preset_is_a_valid_query(name: str) -> None:
    parse(queryform.PRESETS[name])


def test_the_presets_are_the_four_of_the_interface() -> None:
    assert queryform.PRESETS == {
        "m": "mine",
        "d": "due < 7d",
        "b": "blocked",
        "c": "claimed",
    }


def test_a_hostile_form_value_makes_a_query_the_parser_refuses_not_an_injection() -> None:
    text = queryform.to_text(Form(status="x' OR claimed OR 'y"))
    assert parse(text).where is not None
    assert queryform.from_text(text) == Form(status="x' OR claimed OR 'y")
    with pytest.raises(TqError):
        parse(queryform.to_text(Form(status="a\x00b")))
