"""The shared test helpers hold their own guarantees: the ceilings must actually bite."""

from __future__ import annotations

import time

import pytest

from .helpers import DeadlineClock, cpu_ceiling


def test_cpu_ceiling_stops_a_busy_loop_inside_the_block() -> None:
    began = time.monotonic()
    with pytest.raises(AssertionError, match="complexity blow-up"), cpu_ceiling(0.2, "a busy loop"):
        while True:  # never ends on its own: only the in-block ceiling can stop it
            pass
    assert time.monotonic() - began < 30  # hang bound, not a timing window


def test_cpu_ceiling_passes_cheap_work() -> None:
    with cpu_ceiling(2.0, "adding"):
        assert sum(range(1000)) == 499500


def test_the_deadline_clock_stands_still_until_ready_and_then_steps() -> None:
    state = {"ready": False}
    clock = DeadlineClock(lambda: state["ready"])
    assert clock.monotonic() == 0.0
    assert clock.monotonic() == 0.0
    state["ready"] = True
    assert clock.monotonic() == DeadlineClock.STEP
    assert clock.monotonic() == 2 * DeadlineClock.STEP


def test_the_deadline_clock_runs_at_real_speed_after_its_limit_without_a_jump() -> None:
    clock = DeadlineClock(lambda: True)
    last = 0.0
    while clock.now < DeadlineClock.LIMIT:
        last = clock.monotonic()
    assert last == DeadlineClock.LIMIT
    after = clock.monotonic()
    assert after >= last
    real_before = time.monotonic()
    time.sleep(0.2)
    delta = clock.monotonic() - after
    real_delta = time.monotonic() - real_before
    # Real speed: the clock advances by what really passed (at least the sleep, never more than
    # the real time measured around the call), not by a virtual step; holds under oversleep.
    assert delta >= 0.2
    assert delta <= real_delta + 0.05


def test_the_deadline_clock_raises_when_the_child_never_becomes_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DeadlineClock, "HANG_CEILING", 0.2)
    clock = DeadlineClock(lambda: False)
    assert clock.monotonic() == 0.0
    time.sleep(0.3)
    with pytest.raises(AssertionError, match="never reported ready"):
        clock.monotonic()
