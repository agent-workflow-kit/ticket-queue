"""``cells.wrap``: untrusted text as safe lines of at most N terminal cells (issue #40)."""

from __future__ import annotations

import unicodedata

import pytest
from rich.cells import cell_len

from tests.tuihelpers import HOSTILE_TITLES
from ticket_queue.tui import cells

BAD = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}


@pytest.mark.parametrize("width", [1, 2, 3, 5, 10, 30, 200])
@pytest.mark.parametrize("text", HOSTILE_TITLES + ["a b c " * 50, "", "\n\n", "x\n" * 300])
def test_every_line_is_safe_and_fits(text: str, width: int) -> None:
    lines = cells.wrap(text, width)
    assert lines  # at least one (blank) line
    for line in lines:
        assert cell_len(line) <= width, (line, width)
        for ch in line:
            assert unicodedata.category(ch) not in BAD, repr(ch)


def test_words_wrap_at_spaces_and_newlines_are_kept() -> None:
    assert cells.wrap("aaa bbb ccc", 7) == ["aaa bbb", "ccc"]
    assert cells.wrap("one\n\ntwo", 10) == ["one", "", "two"]


def test_a_long_word_is_cut_at_the_width() -> None:
    assert cells.wrap("abcdefghij", 4) == ["abcd", "efgh", "ij"]


def test_a_wide_character_never_overflows_even_at_width_one() -> None:
    assert cells.wrap("中", 1) == ["?"]
    assert cells.wrap("中文", 2) == ["中", "文"]


def test_markup_is_literal() -> None:
    assert cells.wrap("[bold red]x[/]", 40) == ["[bold red]x[/]"]


def test_huge_input_is_bounded() -> None:
    lines = cells.wrap("word " * 2_000_000, 20, max_chars=1000)
    assert sum(len(x) for x in lines) < 1100


def test_zalgo_is_collapsed() -> None:
    lines = cells.wrap("z" + "́" * 60, 20)
    assert lines == ["z<marks>"]
