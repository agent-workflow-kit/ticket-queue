"""``browse --interval`` and ``browse.refresh_interval`` bounds (issue #39)."""

from __future__ import annotations

import pytest

from ticket_queue.exitcodes import TqError
from ticket_queue.tui import bindings, options


def test_the_flag_wins_over_the_configured_interval() -> None:
    assert options.refresh_interval("30s", "120s") == 30.0
    assert options.refresh_interval(None, "2m") == 120.0
    assert options.refresh_interval(None, 0) is None
    assert options.refresh_interval("0s", "120s") is None
    assert options.refresh_interval("0s", 0) is None


@pytest.mark.parametrize("raw", ["5s", "1d", "24h", "300000ms"])
def test_the_bounds_are_inclusive(raw: str) -> None:
    assert options.refresh_interval(raw, "120s") is not None


@pytest.mark.parametrize("raw", ["4s", "1ms", "4999ms", "25h", "2d", "1w", "100y"])
def test_out_of_bounds_exits_two(raw: str) -> None:
    with pytest.raises(TqError) as exc:
        options.refresh_interval(raw, "120s")
    assert exc.value.exit_code == 2 and "--interval" in exc.value.message


def test_an_out_of_bounds_configured_interval_names_the_key() -> None:
    with pytest.raises(TqError) as exc:
        options.refresh_interval(None, "1s")
    assert exc.value.exit_code == 2 and exc.value.reason == "invalid_config"
    assert "browse.refresh_interval" in exc.value.message


def test_a_flag_in_bounds_ignores_a_bad_configured_value() -> None:
    assert options.refresh_interval("10s", "1s") == 10.0


def test_the_help_lists_every_binding_once_with_its_text() -> None:
    lines = "\n".join(bindings.help_lines())
    for b in bindings.BINDINGS:
        assert b.shown in lines and b.help in lines
        assert b.help.strip()
