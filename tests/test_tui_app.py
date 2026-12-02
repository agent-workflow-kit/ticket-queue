"""The list screen under Textual's pilot (issue #39): navigation, tabs, scroll, sort, toggles."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from tests.manualhelpers import dump
from tests.readhelpers import add_claim, add_pin, add_skip, seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import drive, screen_text, settle_workers, table_lines, wait_until
from ticket_queue.tui.app import BrowseApp


def seed_many(n: int = 3, **over: Any) -> None:
    for i in range(1, n + 1):
        seed_ok(f"AB-{i}", title=f"Ticket number {i}", **over)


def keys_shown(app: BrowseApp) -> list[str]:
    return [line.split()[0] for line in table_lines(app)[1:] if line.strip()]


def test_the_list_shows_the_tickets_the_header_and_the_status(tmp_path: Path) -> None:
    seed_ok("AB-1", title="First ticket")
    seed_ok("AB-2", title="Second ticket")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        return screen_text(app)

    text = drive(make_ctx(tmp_path), scenario)
    assert "AB-1" in text and "First ticket" in text and "key" in text
    assert "[all] | zeta | mid" in text and "2 of 2 match" in text


def test_the_cursor_moves_and_is_drawn_reversed(tmp_path: Path) -> None:
    seed_many(5)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        table = app.main.table  # type: ignore[union-attr]

        def reversed_rows() -> list[int]:
            return [
                y
                for y in range(1, table.size.height)
                if any(s.style is not None and s.style.reverse for s in table.render_line(y))
            ]

        assert reversed_rows() == [1]
        await pilot.press("down", "j")
        assert app.state.cursor == 2 and reversed_rows() == [3]
        await pilot.press("up", "k", "k", "k")
        assert app.state.cursor == 0
        await pilot.press("end")
        assert app.state.cursor == 4 and "5/5" in screen_text(app)
        await pilot.press("home")
        assert app.state.cursor == 0
        await pilot.press("pagedown")
        assert app.state.cursor == min(4, table.data_height)

    drive(make_ctx(tmp_path), scenario, size=(80, 8))


def test_tab_switches_boards_and_positions_follow_the_board(tmp_path: Path) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    seed_ok("AB-3", board="mid")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        seen = [screen_text(app)]
        await pilot.press("tab")
        await wait_until(app, pilot, lambda: app.request.board == "zeta", "the zeta tab")
        seen.append(screen_text(app))
        await pilot.press("tab")
        await wait_until(app, pilot, lambda: app.request.board == "mid", "the mid tab")
        seen.append(screen_text(app))
        await pilot.press("tab")
        await wait_until(app, pilot, lambda: app.request.board is None, "the all tab")
        await pilot.press("shift+tab")
        await wait_until(app, pilot, lambda: app.request.board == "mid", "back to mid")
        return seen

    all_, zeta, mid = drive(make_ctx(tmp_path), scenario)
    assert "AB-3" in all_ and "AB-3" not in zeta and "[zeta]" in zeta
    assert "AB-3" in mid and "AB-1" not in mid and "[mid]" in mid


def test_board_flag_starts_on_that_tab(tmp_path: Path) -> None:
    seed_ok("AB-1")
    seed_ok("AB-3", board="mid")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        return screen_text(app)

    text = drive(make_ctx(tmp_path, "--board", "mid"), scenario, board="mid")
    assert "AB-3" in text and "AB-1" not in text and "[mid]" in text


def test_left_and_right_scroll_columns_keeping_key_and_note(tmp_path: Path) -> None:
    seed_many(2)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        before = table_lines(app)[0]
        await pilot.press("right", "l", "l")
        scrolled = table_lines(app)[0]
        assert app.state.offset == 3
        await settle_workers(app)
        app.reload()
        await wait_until(app, pilot, lambda: app.loads >= 2, "a reload")
        assert app.state.offset == 3  # survives a refresh
        await pilot.press("left", "h", "h", "h", "h")
        assert app.state.offset == 0
        return [before, scrolled]

    before, scrolled = drive(make_ctx(tmp_path), scenario, size=(40, 8))
    assert before.startswith("key") and scrolled.startswith("key")
    assert "score" in before and "score" not in scrolled


def test_the_header_cursor_sorts_and_a_second_press_reverses(tmp_path: Path) -> None:
    seed_ok("AB-1", title="b")
    seed_ok("AB-2", title="c")
    seed_ok("AB-3", title="a")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        out: list[Any] = [keys_shown(app)]
        await pilot.press("H")
        assert app.state.header_column == "key"
        await pilot.press("right", "right", "right")  # key, score, pos, title
        assert app.state.header_column == "title"
        await pilot.press("enter")
        out += [keys_shown(app), table_lines(app)[0]]
        await pilot.press("space")
        out += [keys_shown(app), table_lines(app)[0]]
        await pilot.press("escape")
        assert app.state.header_cursor is None
        before = app.state.cursor
        await pilot.press("up")  # the rows move again
        assert app.state.cursor == before - 1
        return out

    ranked, asc, head_a, desc, head_d = drive(make_ctx(tmp_path), scenario)
    assert asc == ["AB-3", "AB-1", "AB-2"] and desc == ["AB-2", "AB-1", "AB-3"]
    assert "title▲" in head_a and "title▼" in head_d
    assert set(ranked) == {"AB-1", "AB-2", "AB-3"}


def test_a_toggles_ineligible_tickets_and_shows_the_reason(tmp_path: Path) -> None:
    seed_many(3)
    add_skip("AB-2")
    add_claim("AB-3", holder="agent-7")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        out = [screen_text(app)]
        await pilot.press("a")
        await wait_until(app, pilot, lambda: app.request.show_all, "the toggle")
        await pilot.press("end")
        out.append(screen_text(app))
        await pilot.press("a")
        await wait_until(app, pilot, lambda: not app.request.show_all, "the toggle off")
        out.append(screen_text(app))
        return out

    plain, everything, back = drive(make_ctx(tmp_path), scenario)
    assert "AB-2" not in plain and "AB-3" not in plain
    assert "AB-2" in everything and "C:agent-7" in everything and "excluded:" in everything
    assert "all tickets" in everything and "all tickets" not in back and "AB-2" not in back


def test_flags_show_pin_claim_and_skip(tmp_path: Path) -> None:
    seed_many(3)
    add_pin("AB-1", 1)
    add_claim("AB-2", holder="agent-1")
    add_skip("AB-3")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: app.request.show_all, "the toggle")
        return screen_text(app)

    text = drive(make_ctx(tmp_path), scenario, size=(120, 12))
    lines = {line.split()[0]: line for line in text.splitlines() if line.startswith("AB-")}
    assert lines["AB-1"].rstrip().endswith("P")
    assert "C:agent-1" in lines["AB-2"] and lines["AB-3"].rstrip().endswith("S")


def test_an_empty_store_says_what_to_do(tmp_path: Path) -> None:
    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        return screen_text(app)

    text = drive(make_ctx(tmp_path), scenario)
    assert "no tickets: nothing has been refreshed yet" in text and "0 of 0 match" in text


def test_a_never_refreshed_board_is_named(tmp_path: Path) -> None:
    from tests.readhelpers import sql

    sql("SELECT 1")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        return screen_text(app)

    text = drive(make_ctx(tmp_path), scenario)
    assert "never refreshed: zeta, mid" in text


def test_a_query_that_matches_nothing_says_so(tmp_path: Path) -> None:
    seed_many(2)
    ctx = make_ctx(tmp_path)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        app.reload(dataclasses.replace(app.request, query="status = 'nope'"))
        await wait_until(app, pilot, lambda: app.snapshot.matched == 0, "the empty result")  # type: ignore[union-attr]
        return screen_text(app)

    assert "no ticket matches the query" in drive(ctx, scenario)


def test_interaction_never_writes_the_store(tmp_path: Path) -> None:
    seed_many(3)
    add_claim("AB-1")
    before = dump()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("down", "a", "tab", "H", "right", "enter", "escape", "end")
        await wait_until(app, pilot, lambda: not _busy(app), "idle")

    drive(make_ctx(tmp_path), scenario)
    assert dump() == before


def _busy(app: BrowseApp) -> bool:
    from tests.tuipilot import active_workers

    return bool(active_workers(app))


def test_q_quits_with_zero_and_the_timer_is_stopped(tmp_path: Path) -> None:
    seed_many(1)
    holder: dict[str, BrowseApp] = {}

    async def run() -> int | None:
        app = BrowseApp(make_ctx(tmp_path), interval=60.0)
        holder["app"] = app
        async with app.run_test(size=(80, 10)) as pilot:
            await wait_until(app, pilot, lambda: app.snapshot is not None, "the snapshot")
            assert app._timer is not None
            await pilot.press("q")
            await pilot.pause()
        return app.return_value

    import asyncio

    assert asyncio.run(run()) == 0
    assert holder["app"]._timer is None


@pytest.mark.parametrize("keys", [("ctrl+c",)])
def test_ctrl_c_quits_too(tmp_path: Path, keys: tuple[str, ...]) -> None:
    seed_many(1)

    async def run() -> int | None:
        app = BrowseApp(make_ctx(tmp_path))
        async with app.run_test(size=(80, 10)) as pilot:
            await wait_until(app, pilot, lambda: app.snapshot is not None, "the snapshot")
            await pilot.press(*keys)
            await pilot.pause()
        return app.return_value

    import asyncio

    assert asyncio.run(run()) == 0
