"""Hostile text, resizes, tiny terminals, large pools and the hidden-ticket differential (#39)."""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from tests.manualhelpers import dump
from tests.readhelpers import add_claim, add_pin, add_skip, seed_ok, set_account
from tests.test_hidden_side_channel import HIDDEN_CONFIG, tombstone
from tests.tuihelpers import HOSTILE_TITLES, make_ctx
from tests.tuipilot import drive, idle, screen_text, table_lines, wait_until
from ticket_queue.tui import screens
from ticket_queue.tui.app import BrowseApp
from ticket_queue.tui.screens import HelpScreen, QueryPanel

BAD_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
WIDTHS = [200, 80, 30, 20, 10]


def assert_printable(text: str) -> None:
    for ch in text:
        if ch == "\n":
            continue
        assert unicodedata.category(ch) not in BAD_CATEGORIES, f"unsafe {ch!r} in {text!r}"
        assert unicodedata.category(ch) != "Zs" or ch == " ", f"odd space {ch!r}"


def hostile_world() -> None:
    for i, text in enumerate(HOSTILE_TITLES, start=1):
        key = f"AB-{i}"
        seed_ok(
            key,
            title=text,
            status={"name": text, "category": "new"},
            priority={"name": text, "rank": 2},
            labels=[text],
            sprints=[{"id": 1, "name": text, "state": "active", "start": None, "end": None}],
            assignee={"account_id": "x", "display_name": text},
            epic={"key": "EP-1", "title": text},
        )
    add_claim("AB-1", holder="\x1b[31mred‮hold")
    add_claim("AB-2", holder="x" * 300)
    add_skip("AB-3", reason="\x1b]0;pwn\x07")
    add_pin("AB-4", 1)


@pytest.mark.parametrize("width", WIDTHS)
def test_hostile_ticket_text_is_printable_in_every_field_at_every_width(
    tmp_path: Path, width: int
) -> None:
    hostile_world()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        seen = []
        for column_steps in range(0, 12):
            await pilot.press("right") if column_steps else None
            seen.append(screen_text(app))
        await pilot.press("a")
        await wait_until(app, pilot, lambda: app.request.show_all, "all tickets")
        await pilot.press("end")
        seen.append(screen_text(app))
        # sort by every column, both ways, with the header cursor
        await pilot.press("H")
        for _ in range(11):
            await pilot.press("enter", "enter", "right")
            seen.append(screen_text(app))
        return seen

    for text in drive(make_ctx(tmp_path), scenario, size=(width, 14)):
        assert_printable(text)
        assert all(len(line) <= width for line in text.splitlines()), width


def test_markup_looking_text_is_shown_literally(tmp_path: Path) -> None:
    seed_ok("AB-1", title="[bold red]markup[/] [link=http://x]click[/link] {x} $y")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        return screen_text(app)

    text = drive(make_ctx(tmp_path), scenario, size=(120, 8))
    assert "[bold red]markup[/] [link=http://x]click[/link] {x} $y" in text


def test_hostile_text_never_gets_a_colour_or_a_style_beyond_the_fixed_ones(
    tmp_path: Path,
) -> None:
    hostile_world()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> set[Any]:
        table = app.main.table  # type: ignore[union-attr]
        styles = set()
        for y in range(table.size.height):
            for seg in table.render_line(y):
                if seg.style is not None:
                    styles.add((seg.style.color, seg.style.bgcolor, seg.style.link))
        return styles

    assert drive(make_ctx(tmp_path), scenario, size=(120, 14)) <= {(None, None, None)}


def test_the_panel_and_the_help_print_nothing_unsafe_with_hostile_boards_and_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile_world()
    monkeypatch.setattr(screens, "PREVIEW_DELAY", 0.001)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        out = []
        await pilot.press("F")
        await wait_until(app, pilot, lambda: isinstance(app.screen, QueryPanel), "panel")
        panel = app.screen
        panel.query_one("#q").value = "title = '\x1b[2J' OR ‮"  # type: ignore[attr-defined]
        await idle(app, pilot)
        panel.preview()  # type: ignore[attr-defined]
        await idle(app, pilot)
        out.append(panel.counts)  # type: ignore[attr-defined]
        for line in panel._board_lines():  # type: ignore[attr-defined]
            out.append(line)
        await pilot.press("escape")
        await pilot.press("question_mark")
        await wait_until(app, pilot, lambda: isinstance(app.screen, HelpScreen), "help")
        return out

    for text in drive(make_ctx(tmp_path), scenario):
        assert_printable(text)


@pytest.mark.parametrize("size", [(200, 40), (80, 24), (30, 10), (20, 6), (10, 4), (10, 2)])
def test_a_resize_through_every_width_keeps_the_screen_whole(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    hostile_world()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        for w in (200, 80, 30, 20, 10, 80, 10, 200):
            await pilot.resize_terminal(w, size[1])
            await idle(app, pilot)
            out[w] = table_lines(app)
            assert all(len(line) == w for line in out[w]), (w, out[w])
            assert app.main.table.size.width == w  # type: ignore[union-attr]
            if w <= 10:
                header = out[w][0]
                assert header.startswith("key") and "score" not in header
            else:
                assert "key" in out[w][0]
        return out

    drive(make_ctx(tmp_path), scenario, size=size)


def test_resizing_with_the_panel_and_the_help_open_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile_world()
    monkeypatch.setattr(screens, "PREVIEW_DELAY", 0.001)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("F")
        await wait_until(app, pilot, lambda: isinstance(app.screen, QueryPanel), "panel")
        for w, h in ((200, 40), (30, 8), (10, 3), (20, 6), (80, 24)):
            await pilot.resize_terminal(w, h)
            await idle(app, pilot)
        await pilot.press("escape")
        await pilot.press("question_mark")
        await wait_until(app, pilot, lambda: isinstance(app.screen, HelpScreen), "help")
        for w, h in ((10, 3), (200, 40), (30, 8)):
            await pilot.resize_terminal(w, h)
            await idle(app, pilot)
        await pilot.press("escape")
        await pilot.press("slash")
        for w, h in ((10, 3), (80, 24)):
            await pilot.resize_terminal(w, h)
            await idle(app, pilot)
        await pilot.press("escape")
        await idle(app, pilot)

    drive(make_ctx(tmp_path), scenario)


@pytest.mark.parametrize("size", [(10, 3), (10, 2), (4, 2), (3, 1), (1, 1)])
def test_a_terminal_too_small_to_use_still_draws_without_failing(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("down", "up", "right", "left", "H", "enter", "escape", "a", "tab")
        await idle(app, pilot)
        assert_printable(screen_text(app))

    drive(make_ctx(tmp_path), scenario, size=size)


def test_an_empty_pool_at_every_width(tmp_path: Path) -> None:
    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        for w in WIDTHS:
            await pilot.resize_terminal(w, 6)
            await idle(app, pilot)
            await pilot.press("down", "end", "right", "enter", "a")
            await idle(app, pilot)
            assert all(len(line) == w for line in table_lines(app))

    drive(make_ctx(tmp_path), scenario, size=(80, 6))


def test_a_pool_of_thousands_is_windowed_and_navigable(tmp_path: Path) -> None:
    from tests.manualhelpers import seed
    from ticket_queue import statedir

    for i in range(1, 2501):
        seed(
            f"AB-{i}",
            title=f"Ticket {i}",
            sprints=[{"id": 1, "name": "S", "state": "active", "start": None, "end": None}],
        )

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        out = [screen_text(app)]
        await pilot.press("end")
        out.append(screen_text(app))
        await pilot.press("pageup", "pageup")
        out.append(screen_text(app))
        await pilot.press("H", "right", "enter", "enter")  # sort 2500 rows by score, descending
        out.append(screen_text(app))
        return out

    first, last, up, sorted_ = drive(make_ctx(tmp_path), scenario, size=(80, 12))
    assert "1/2500" in first and "2500/2500" in last and "2500 of 2500 match" in last
    assert sorted_.count("\n") == first.count("\n")  # one screenful, whatever the size of the pool
    assert statedir.state_directory().exists()


def test_a_hidden_ticket_changes_nothing_on_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def world(root: Path, with_hidden: bool) -> list[str]:
        monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
        set_account("acct-me")
        for k in ("AB-1", "AB-2", "AB-3"):
            seed_ok(k)
        add_claim("AB-2")
        if with_hidden:
            seed_ok("SECRET-3")
            tombstone("SECRET-9")
            add_pin("SECRET-3", 1)
            add_pin("AB-3", 2)
            add_claim("SECRET-3")
        else:
            add_pin("AB-3", 1)
        ctx = make_ctx(root, config=HIDDEN_CONFIG)

        async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
            out = [screen_text(app)]
            await pilot.press("a")
            await wait_until(app, pilot, lambda: app.request.show_all, "all")
            out.append(screen_text(app))
            await pilot.press("end")
            out.append(screen_text(app))
            await pilot.press("tab")
            await wait_until(app, pilot, lambda: app.request.board == "zeta", "zeta")
            out.append(screen_text(app))
            return out

        return drive(ctx, scenario, size=(100, 14))

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    plain = world(a, False)
    hidden = world(b, True)
    assert plain == hidden
    assert all("SECRET" not in screen for screen in hidden)


def test_no_colour_environment_runs_and_sets_no_colours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    monkeypatch.setenv("NO_COLOR", "1")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> bool:
        return app.no_color

    assert drive(make_ctx(tmp_path), scenario) is True


def test_the_app_is_ansi_so_the_terminals_own_background_shows(tmp_path: Path) -> None:
    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> bool:
        return bool(app.ansi_color) and "ansi" in app.screen.pseudo_classes

    assert drive(make_ctx(tmp_path), scenario) is True


def test_the_store_is_never_written_by_hostile_browsing(tmp_path: Path) -> None:
    hostile_world()
    before = dump()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a", "end", "H", "right", "enter", "escape", "tab", "tab", "slash")
        await idle(app, pilot)

    drive(make_ctx(tmp_path), scenario)
    assert dump() == before
