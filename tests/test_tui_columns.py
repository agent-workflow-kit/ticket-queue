"""Columns, layout, cell texts and the header sort of the list (issue #39)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from ticket_queue import render
from ticket_queue.query import UNKNOWN
from ticket_queue.tui import columns
from ticket_queue.tui.rows import Row, sort_rows


def row(key: str = "AB-1", **values: object) -> Row:
    base: dict[str, object] = {
        "key": key,
        "score": Decimal("12.5"),
        "pos": 1,
        "title": "A title",
        "status": "Open",
        "pri": "High",
        "est": 3,
        "sprint": "S1",
        "age": timedelta(days=3),
    }
    base.update(values)
    return Row("main", key, "zeta", True, 1, base, "P")


WIDTHS = {c: w for c, _, w, _ in columns.COLUMNS}


def test_the_texts_of_one_row() -> None:
    r = row()
    got = {c: columns.cell_text(r, c) for c in columns.IDS}
    assert got == {
        "key": "AB-1",
        "note": "",
        "score": "12.50",
        "pos": "1",
        "title": "A title",
        "status": "Open",
        "pri": "High",
        "est": "3",
        "sprint": "S1",
        "age": "3d",
        "flags": "P",
    }


def test_unknown_is_a_question_mark_and_absent_is_empty() -> None:
    r = row(title=UNKNOWN, pri=None, est=UNKNOWN, age=UNKNOWN, score=UNKNOWN)
    assert [columns.cell_text(r, c) for c in ("title", "pri", "est", "age", "score")] == [
        "?",
        "",
        "?",
        "?",
        "?",
    ]


@pytest.mark.parametrize(
    ("delta", "text"),
    [
        (timedelta(minutes=5), "5m"),
        (timedelta(hours=7), "7h"),
        (timedelta(days=6), "6d"),
        (timedelta(days=7), "1w"),
        (timedelta(days=-1), "<0"),
    ],
)
def test_ages(delta: timedelta, text: str) -> None:
    assert columns.age_text(delta) == text


def test_a_huge_estimate_never_builds_a_huge_string() -> None:
    assert columns.cell_text(row(est=Decimal("1e999999")), "est") == "?"
    assert columns.cell_text(row(est=Decimal("NaN")), "est") == "?"
    assert columns.cell_text(row(est=Decimal("0.5")), "est") == "0.5"


def test_the_note_names_stale_changed_and_refreshing() -> None:
    r = row()
    r.stale_code = "auth_required"
    assert columns.note_text(r, changed=True, refreshing=True) == (
        "[refreshing] [stale: auth_required] [changed]"
    )
    assert columns.note_text(row(), changed=False) == ""


@pytest.mark.parametrize("width", [200, 80, 30, 20, 11, 10, 5, 1, 0])
@pytest.mark.parametrize("offset", [0, 3, 99])
def test_a_layout_never_exceeds_the_width_and_keeps_key_first(width: int, offset: int) -> None:
    lay = columns.layout({**WIDTHS, "note": 12}, width, offset)
    assert lay.total <= width
    if width > 0:
        assert lay.slots[0].column == "key"
    xs = [(s.x, s.x + s.width) for s in lay.slots]
    assert all(a < b for a, b in xs) and all(xs[i][1] < xs[i + 1][0] for i in range(len(xs) - 1))
    texts = {c: "x" * 80 for c in columns.IDS}
    line = columns.render_line(lay, texts, width)
    assert render.display_width(line) == width


def test_at_ten_columns_or_fewer_only_the_key_shows() -> None:
    for w in (10, 7, 3):
        assert columns.layout({**WIDTHS, "note": 12}, w, 0).ids() == ["key"]
    assert columns.layout({**WIDTHS, "note": 12}, 11, 0).ids()[0] == "key"
    assert len(columns.layout({**WIDTHS, "note": 12}, 11, 0).ids()) >= 1


def test_scrolling_drops_the_first_scrolling_columns_and_keeps_key_and_note() -> None:
    full = columns.layout({**WIDTHS, "note": 12}, 200, 0).ids()
    moved = columns.layout({**WIDTHS, "note": 12}, 200, 3).ids()
    assert full[:2] == moved[:2] == ["key", "note"]
    assert "score" in full and "score" not in moved and "title" not in moved
    assert moved[2] == "est" or moved[2] == columns.SCROLLING[3]


def test_a_note_column_with_no_note_takes_no_room() -> None:
    assert "note" not in columns.layout({**WIDTHS, "note": 0}, 80, 0).ids()


def test_the_wide_terminal_shows_every_column() -> None:
    assert columns.layout({**WIDTHS, "note": 12}, 200, 0).ids() == list(columns.IDS)


def test_sorting_is_by_parsed_value_with_unknown_last_both_ways() -> None:
    rows = [
        row("AB-10", est=Decimal("10")),
        row("AB-2", est=Decimal("2")),
        row("AB-5", est=UNKNOWN),
        row("AB-7", est=None),
        row("AB-3", est=Decimal("3")),
    ]
    asc = [r.key for r in sort_rows(rows, "est", desc=False)]
    desc = [r.key for r in sort_rows(rows, "est", desc=True)]
    assert asc == ["AB-2", "AB-3", "AB-10", "AB-5", "AB-7"]
    assert desc == ["AB-10", "AB-3", "AB-2", "AB-5", "AB-7"]


def test_keys_sort_by_number_not_text_and_text_is_ascii_case_insensitive() -> None:
    rows = [row("AB-10", title="b"), row("AB-2", title="B"), row("AB-1", title="a")]
    assert [r.key for r in sort_rows(rows, "key", desc=False)] == ["AB-1", "AB-2", "AB-10"]
    assert [r.key for r in sort_rows(rows, "title", desc=False)] == ["AB-1", "AB-2", "AB-10"]


def test_ages_sort_by_duration_not_text() -> None:
    rows = [row("AB-1", age=timedelta(days=30)), row("AB-2", age=timedelta(days=9))]
    assert [r.key for r in sort_rows(rows, "age", desc=False)] == ["AB-2", "AB-1"]
