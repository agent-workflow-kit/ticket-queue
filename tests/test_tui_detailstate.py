"""The detail pane's state and layout (issue #40, no Textual)."""

from __future__ import annotations

import pytest
from rich.cells import cell_len

from tests.tuihelpers import HOSTILE_TITLES
from ticket_queue.tui import detail
from ticket_queue.tui.detailstate import DetailState
from ticket_queue.tui.rows import Row


def a_row(title: str = "T") -> Row:
    return Row(
        site="main", key="AB-1", board="zeta", eligible=True, position=1,
        values={"key": "AB-1", "title": title, "score": 1.5, "pos": 1}, flags="P",
    )  # fmt: skip


def loaded(**sections: list[str]) -> detail.Detail:
    d = detail.Detail("main:AB-1", "main", "AB-1", "u1", "zeta")
    d.sections = {
        "facts": ["fact one"], "description": ["desc"], "score": ["why"], "links": ["lnk"],
        "history": ["hist"], **sections,
    }  # fmt: skip
    return d


def texts(state: DetailState, width: int = 40) -> list[str]:
    return [t for t, _ in state.lines(width)]


def test_before_the_data_arrives_the_row_is_shown() -> None:
    state = DetailState("main:AB-1", a_row("Hello"), set())
    out = texts(state)
    assert any("Hello" in t for t in out) and any("loading" in t for t in out)
    assert out[0] == "- 1 facts"


def test_every_section_has_a_header_with_its_digit() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded())
    heads = [t for t, h in state.lines(60) if h]
    assert heads == [
        "- 1 facts", "- 2 description", "- 3 score and eligibility", "- 4 links and blockers",
        "- 5 comments", "- 6 claim and manual-order history",
    ]  # fmt: skip


def test_toggle_collapses_and_opens_a_section() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded())
    assert state.toggle(2) == "description"
    assert "desc" not in texts(state) and "+ 2 description" in texts(state)
    state.toggle(2)
    assert "desc" in texts(state)
    assert state.toggle(7) is None and state.toggle(0) is None


def test_collapsed_at_start_comes_from_the_names_given() -> None:
    state = DetailState("main:AB-1", a_row(), {"comments", "history"})
    assert not state.comments_open and "+ 5 comments" in texts(state)


def test_comments_states() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded())
    state.set_comments(loading=True)
    assert "(loading...)" in texts(state)
    state.set_comments(error="comments unavailable: x")
    assert "comments unavailable: x" in texts(state)
    state.set_comments(detail.Comments(("Ann  2026", "  hi")))
    assert "  hi" in texts(state)


@pytest.mark.parametrize("width", [1, 3, 10, 20, 80])
def test_every_line_fits_and_is_safe_at_every_width(width: int) -> None:
    state = DetailState("main:AB-1", a_row(HOSTILE_TITLES[0]), set())
    state.set_data(
        loaded(facts=HOSTILE_TITLES, description=HOSTILE_TITLES * 2, score=["x" * 400], links=[""])
    )
    state.set_comments(detail.Comments(tuple(HOSTILE_TITLES)))
    for line, _ in state.lines(width):
        assert cell_len(line) <= width
        assert "\x1b" not in line and "\x00" not in line and "‮" not in line


def test_lines_are_cached_per_width_and_version() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded())
    first = state.lines(30)
    assert state.lines(30) is first
    assert state.lines(31) is not first
    state.toggle(1)
    assert state.lines(30) is not first


def test_scrolling_is_clamped_and_resets_when_the_text_gets_shorter() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded(description=[f"line {i}" for i in range(100)]))
    state.scroll(10**9, height=10, width=30)
    assert state.top == len(state.lines(30)) - 10
    state.scroll(-(10**9), height=10, width=30)
    assert state.top == 0
    state.scroll(50, height=10, width=30)
    state.toggle(2)  # the text is shorter now
    state.scroll(0, height=10, width=30)
    assert state.top <= max(0, len(state.lines(30)) - 10)


def test_a_huge_section_is_windowed_not_all_wrapped() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded(description=["w " * 500] * 400))
    assert len(state.lines(10)) <= detail.MAX_PANE_LINES + 10


@pytest.mark.parametrize("width", [3, 4])
def test_a_narrow_pane_never_overflows_after_a_space_break(width: int) -> None:
    state = DetailState("main:AB-1", a_row("a bcdef\x00"), set())
    state.set_data(
        loaded(description=["a bcdef\x00", "ab cdefgh ij\x00\x1b"], facts=["a bcdef\x00"])
    )
    for line, _ in state.lines(width):
        assert cell_len(line) <= width, line


def test_a_logical_line_over_the_wrap_cap_ends_with_a_count() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded(description=["x" * 4000 + "y" * 123]))
    assert "(123 more characters)" in texts(state)


def test_a_logical_line_at_the_wrap_cap_has_no_marker() -> None:
    state = DetailState("main:AB-1", a_row(), set())
    state.set_data(loaded(description=["x" * 4000]))
    assert not any("more characters" in t for t in texts(state))
