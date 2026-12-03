"""The cell cutter of the list (issue #39): hostile text, widths, code-point and mark limits."""

from __future__ import annotations

import pytest

from ticket_queue import render
from ticket_queue.tui import cells

from .helpers import cpu_ceiling

HOSTILE = [
    "\x1b[2J\x1b]0;owned\x07title",
    "evil‮txt.exe",  # a right-to-left override
    "a‍b⁦c⁩",  # zero-width joiner, isolates
    "nul\x00byte\x7f\x9b",
    "line\nbreak\r\ttab",
    "﻿bom \ud800 lone",
    "z" + "́" * 40,  # zalgo
    "中文" * 30,  # wide
    "\U0001f469‍\U0001f4bb" * 10,
]


@pytest.mark.parametrize("text", HOSTILE)
@pytest.mark.parametrize("width", [1, 2, 4, 10, 30, 200])
def test_a_cell_never_carries_a_control_or_format_character_and_fits(text: str, width: int) -> None:
    out = cells.fit(text, width)
    assert render.display_width(out) <= width
    assert out == render.sanitize_line(out)  # nothing left to mark
    assert len(out) <= width * cells.CODE_POINTS_PER_CELL


def test_short_safe_text_is_unchanged() -> None:
    assert cells.fit("Fix the login", 20) == "Fix the login"


def test_an_overlong_cell_ends_with_an_ellipsis_in_exactly_the_width() -> None:
    out = cells.fit("abcdefghij", 6)
    assert out == "abcde…" and render.display_width(out) == 6


def test_the_key_is_cut_from_the_left() -> None:
    assert cells.fit("PROJECT-1234", 7, from_left=True) == "…T-1234"


def test_a_wide_character_is_never_split() -> None:
    out = cells.fit("中" * 5, 4)
    assert out == "中…" and render.display_width(out) == 3


def test_a_run_of_combining_marks_over_three_is_one_marker() -> None:
    out = cells.fit("e" + "́" * 4 + "x", 20)
    assert out == "e<marks>x"
    assert cells.fit("e" + "́" * 3 + "x", 20) == "e" + "́" * 3 + "x"


def test_a_marker_is_never_cut_in_half() -> None:
    out = cells.fit(
        "ab\x1bcd", 6
    )  # "ab<U+001B>cd" is 12 cells: the marker moves whole or not at all
    assert "<U+" not in out or "<U+001B>" in out


def test_zero_or_negative_width_is_empty() -> None:
    assert cells.fit("abc", 0) == "" and cells.fit("abc", -3) == ""


def test_width_one_is_an_ellipsis_for_longer_text_and_the_text_when_it_fits() -> None:
    assert cells.fit("abc", 1) == "…" and cells.fit("a", 1) == "a"


def test_a_megabyte_title_costs_the_same_as_a_short_one() -> None:
    with cpu_ceiling(10.0, "fitting a megabyte title"):
        out = cells.fit("x\x1b" * 500_000, 20)
    assert render.display_width(out) <= 20


def test_pad_reaches_the_width_in_cells() -> None:
    assert cells.pad("中", 4) == "中  "
    assert cells.pad("ab", 5, right=True) == "   ab"


CELL_REPROS = [
    "☰" * 20,  # U+2630: narrow for unicodedata, two cells for Rich
    "한" + "ᅡ" * 20,  # Hangul vowel jamo after a syllable
    "👍🏽" * 20,  # emoji with a skin-tone modifier
    "देवि" * 20,  # a spacing combining mark (Mc)
    "☰한ᅡ👍🏽ि" * 8,
]


@pytest.mark.parametrize("text", CELL_REPROS)
@pytest.mark.parametrize("width", [80, 30, 10])
def test_fit_and_pad_agree_with_the_cell_width_textual_uses(text: str, width: int) -> None:
    from rich.cells import cell_len

    out = cells.fit(text, width)
    assert cell_len(out) <= width
    assert cell_len(cells.pad(out, width)) == width
    assert cell_len(cells.pad(out, width, right=True)) == width
    cut = cells.fit(text, width, from_left=True)
    assert cell_len(cut) <= width
    assert cell_len(cells.pad(cut, width)) == width


# -- wrap never overflows (round 1, R1) ----------------------------------------------------

_FUZZ_PIECES = [
    "a", "bc", "def", " ", " ", "  ", "\x00", "\x1b", "‮", "⁦", "́", "́́́́", "中", "文字", "[", "]",
    "[b]", "\U0001f469‍\U0001f4bb", "\t",
]  # fmt: skip


def test_wrap_after_a_space_break_never_exceeds_the_width() -> None:
    lines = cells.wrap("a bcdef\x00", 8)
    assert all(cells.cell_len(x) <= 8 for x in lines), lines


def test_wrap_fuzz_every_line_fits() -> None:
    import random

    rng = random.Random(40)
    for _ in range(2000):
        text = "".join(rng.choice(_FUZZ_PIECES) for _ in range(rng.randint(1, 25)))
        width = rng.randint(3, 20)
        for line in cells.wrap(text, width):
            assert cells.cell_len(line) <= width, (text, width, line)
