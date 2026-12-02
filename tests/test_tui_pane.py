"""The detail pane in the running app (issue #40): open, sections, comments, races, hostile text."""

from __future__ import annotations

import asyncio
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from tests.detailhelpers import comment_calls, scenario, with_comments
from tests.fakes import FakeBins, ticket
from tests.manualhelpers import CONFIG, dump
from tests.readhelpers import add_claim, add_pin, add_skip, seed_ok
from tests.test_hidden_side_channel import HIDDEN_CONFIG, tombstone
from tests.tuihelpers import HOSTILE_TITLES, make_ctx
from tests.tuipilot import DEADLINE_S, drive, has_pane, idle, pane_lines, pane_text, wait_until
from ticket_queue.tui import detail
from ticket_queue.tui.app import BrowseApp

BAD = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}


async def open_pane(app: BrowseApp, pilot: Pilot[Any]) -> None:
    await pilot.press("enter")
    await wait_until(
        app, pilot, lambda: has_pane(app) and app.detail is not None and app.detail.data is not None,
        "the pane's data",
    )  # fmt: skip


async def only_section(pilot: Pilot[Any], number: int) -> None:
    """Collapse every section but ``number`` (the small test terminals show few lines)."""
    for n in range(1, 7):
        if n != number:
            await pilot.press(str(n))


async def show_all(app: BrowseApp, pilot: Pilot[Any]) -> None:
    await pilot.press("a")
    await wait_until(app, pilot, lambda: app.request.show_all, "all tickets")


async def only_section(pilot: Pilot[Any], number: int) -> None:
    """Collapse every section but ``number`` (the small test terminals show few lines)."""
    for n in range(1, 7):
        if n != number:
            await pilot.press(str(n))


async def show_all(app: BrowseApp, pilot: Pilot[Any]) -> None:
    await pilot.press("a")
    await wait_until(app, pilot, lambda: app.request.show_all, "all tickets")


def test_enter_opens_the_pane_from_the_stored_row_and_escape_closes_it(tmp_path: Path) -> None:
    seed_ok("AB-1", title="First ticket", description="the description")
    seed_ok("AB-2", title="Second ticket")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("down")
        await pilot.press("enter")
        assert has_pane(app) and app.detail is not None
        assert "main:AB-2" in pane_text(app)  # the stored row is there before any answer
        await wait_until(app, pilot, lambda: app.detail.data is not None, "data")  # type: ignore[union-attr]
        text = pane_text(app)
        assert "Second ticket" in text and "- 3 score and eligibility" in text
        await pilot.press("escape")
        await wait_until(app, pilot, lambda: not has_pane(app), "closed")
        assert app.detail is None

    drive(make_ctx(tmp_path), run, size=(100, 40))


def test_enter_on_an_empty_list_opens_nothing(tmp_path: Path) -> None:
    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("enter")
        await idle(app, pilot)
        assert not has_pane(app) and app.detail is None

    drive(make_ctx(tmp_path), run)


def test_digits_toggle_sections_and_scrolling_is_bounded(tmp_path: Path) -> None:
    seed_ok("AB-1", description="\n".join(f"desc line {i}" for i in range(80)))

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await open_pane(app, pilot)
        await only_section(pilot, 2)
        assert "desc line 0" in pane_text(app)
        await pilot.press("2")
        assert "desc line 0" not in pane_text(app) and "+ 2 description" in pane_text(app)
        await pilot.press("2")
        assert "desc line 0" in pane_text(app)
        await pilot.press("end")
        assert "desc line 79" in pane_text(app)
        top = app.detail.top  # type: ignore[union-attr]
        await pilot.press("pagedown", "down", "down")
        assert app.detail.top == top  # type: ignore[union-attr]
        await pilot.press("home")
        assert app.detail.top == 0  # type: ignore[union-attr]
        await pilot.press("pagedown")
        assert app.detail.top > 0  # type: ignore[union-attr]

    drive(make_ctx(tmp_path), run, size=(60, 12))


def test_the_pane_is_a_read_only_view(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1")
    before = dump()

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await show_all(app, pilot)
        await open_pane(app, pilot)
        await pilot.press("1", "2", "3", "4", "6", "end", "home", "escape")
        await idle(app, pilot)

    drive(make_ctx(tmp_path), run)
    assert dump() == before


# -- comments ------------------------------------------------------------------------------


def test_comments_are_read_when_the_section_opens_and_not_before(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    scenario(fakebin, with_comments("AB-1", ["first comment", "second comment"]))
    config = CONFIG + "browse:\n  detail_collapsed: [comments]\n"

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await open_pane(app, pilot)
        await idle(app, pilot)
        assert comment_calls(fakebin) == []
        assert "+ 5 comments" in pane_text(app) and "first comment" not in pane_text(app)
        await pilot.press("5")
        await wait_until(
            app,
            pilot,
            lambda: app.detail.comments is not None,
            "the comments",  # type: ignore[union-attr]
        )
        assert "first comment" in pane_text(app)
        assert len(comment_calls(fakebin)) == 1
        await pilot.press("5", "5")  # collapse and open again: the cache answers
        await idle(app, pilot)
        assert len(comment_calls(fakebin)) == 1 and "second comment" in pane_text(app)

    drive(make_ctx(tmp_path, config=config), run, size=(100, 80))


def test_an_open_comments_section_is_read_once_with_the_pane(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    scenario(fakebin, with_comments("AB-1", ["one"]), with_comments("AB-2", ["two"]))

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await open_pane(app, pilot)
        await wait_until(app, pilot, lambda: app.detail.comments is not None, "comments")  # type: ignore[union-attr]
        await pilot.press("escape")
        await pilot.press("enter")  # the same ticket again: the cache
        await wait_until(
            app, pilot, lambda: app.detail is not None and app.detail.comments is not None, "again"
        )
        assert len(comment_calls(fakebin)) == 1
        await pilot.press("escape", "down", "enter")  # another ticket: another read
        await wait_until(
            app, pilot, lambda: app.detail is not None and app.detail.comments is not None
            and "two" in pane_text(app), "the second ticket's comments",
        )  # fmt: skip
        assert len(comment_calls(fakebin)) == 2

    drive(make_ctx(tmp_path), run, size=(100, 80))


def test_a_comments_failure_is_shown_and_not_cached(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_ok("AB-1")
    scenario(fakebin, ticket("OTHER-1"))  # ticketctl does not know AB-1: the read fails

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await open_pane(app, pilot)
        await wait_until(app, pilot, lambda: app.detail.comments_error != "", "the error")  # type: ignore[union-attr]
        assert "comments unavailable" in pane_text(app)
        assert len(app.comment_cache) == 0

    drive(make_ctx(tmp_path), run, size=(100, 80))


def test_hostile_comments_are_printable(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_ok("AB-1")
    scenario(fakebin, with_comments("AB-1", HOSTILE_TITLES[:6]))

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await open_pane(app, pilot)
        await wait_until(app, pilot, lambda: app.detail.comments is not None, "comments")  # type: ignore[union-attr]
        await pilot.press("end")
        return pane_text(app)

    text = drive(make_ctx(tmp_path), run, size=(80, 30))
    assert all(unicodedata.category(c) not in BAD for c in text if c != "\n")


# -- races ---------------------------------------------------------------------------------


class Gate:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.real = detail.load
        self.event = threading.Event()
        self.entered = threading.Event()
        self.gated = False
        monkeypatch.setattr(detail, "load", self.load)

    def load(self, ctx: Any, ref: str, now: Any = None) -> Any:
        if self.gated:
            self.gated = False  # only the first call waits
            self.entered.set()
            if not self.event.wait(DEADLINE_S):
                raise AssertionError("never released")
            return self.real(ctx, ref, now)  # the answer of the old read, whatever changed since
        return self.real(ctx, ref, now)


async def until(pilot: Pilot[Any], condition: Any, what: str) -> None:
    end = time.monotonic() + DEADLINE_S
    while not condition():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await pilot.pause()
        await asyncio.sleep(0)


def test_a_refresh_racing_the_detail_load_never_lets_the_old_answer_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1", title="old title")
    gate = Gate(monkeypatch)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        gate.gated = True
        await pilot.press("enter")
        await until(pilot, gate.entered.is_set, "the gated detail read")
        # the ticket changes in the store and a refresh-like reload asks for the detail again
        from tests.readhelpers import seed_ok as reseed

        reseed("AB-1", title="new title", updated="2026-11-09T10:00:00Z")
        app.load_detail()
        await until(pilot, lambda: app.detail is not None and app.detail.data is not None, "new")
        assert "new title" in pane_text(app)
        gate.event.set()  # the old read answers last
        await idle(app, pilot)
        await pilot.pause()
        assert "new title" in pane_text(app) and "old title" not in pane_text(app)

    try:
        drive(make_ctx(tmp_path), run, size=(100, 40))
    finally:
        gate.event.set()


def test_a_comments_answer_from_before_a_refresh_is_dropped_and_read_again(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    scenario(fakebin, with_comments("AB-1", ["fresh"]))
    release = threading.Event()
    entered = threading.Event()
    real = detail.load_comments
    calls: list[int] = []

    def slow(cfg: Any, site: str, key: str) -> Any:
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            if not release.wait(DEADLINE_S):
                raise AssertionError("never released")
        return real(cfg, site, key)

    monkeypatch.setattr(detail, "load_comments", slow)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("enter")
        await until(pilot, entered.is_set, "the first comments read")
        app._comment_epoch += 1  # what a finished refresh does
        app.comment_cache.clear()
        release.set()
        await until(pilot, lambda: len(calls) == 2, "the second read")
        await until(
            pilot, lambda: app.detail is not None and app.detail.comments is not None, "shown"
        )
        assert "fresh" in pane_text(app)
        assert len(app.comment_cache) == 1

    try:
        drive(make_ctx(tmp_path), run, size=(100, 40))
    finally:
        release.set()


# -- hidden and vanished tickets -----------------------------------------------------------


def test_a_ticket_that_becomes_hidden_before_the_detail_loads_closes_the_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("SECRET-1", title="secret title")
    seed_ok("AB-1")
    gate = Gate(monkeypatch)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("end")  # SECRET-1 sorts after AB-1 or before; find it
        while app.state.current is not None and app.state.current.key != "SECRET-1":
            await pilot.press("up")
        gate.gated = True
        await pilot.press("enter")
        await until(pilot, gate.entered.is_set, "the gated read")
        tombstone("SECRET-1")  # now hidden (a refresh did it)
        gate.event.set()
        await until(pilot, lambda: not has_pane(app), "the pane to close")
        assert "main:SECRET-1 is no longer listed" in app.message
        assert "secret title" not in app.message

    try:
        drive(make_ctx(tmp_path, config=CONFIG + "hidden:\n  projects: [NOPE]\n"), run)
    finally:
        gate.event.set()


def _hide(key: str) -> None:
    from datetime import UTC, datetime, timedelta

    from ticket_queue import ticketstore
    from ticket_queue.hiddenrules import HiddenRules
    from ticket_queue.store import Store

    with Store.open() as store, store.write() as tx:
        ticketstore.write_ticket(
            tx,
            ticket(key),
            read_at=datetime.now(UTC) - timedelta(minutes=1),
            hidden=HiddenRules(projects=[key.split("-")[0]]),
            board="zeta",
        )


def test_a_vanished_ticket_gets_the_same_note_as_a_hidden_one(tmp_path: Path) -> None:
    from tests.readhelpers import sql
    from ticket_queue.tui.detailstate import DetailState

    seed_ok("AB-1")
    seed_ok("CD-1")
    messages: list[str] = []

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        rows = {r.key: r for r in app.state.rows}
        _hide("AB-1")  # hidden after the list was read
        sql("DELETE FROM board_members WHERE key = 'CD-1'")
        sql("DELETE FROM tickets WHERE key = 'CD-1'")
        for key in ("AB-1", "CD-1"):
            app.detail = DetailState(f"main:{key}", rows[key], set())
            app.load_detail()
            await wait_until(app, pilot, lambda: app.detail is None, "the pane to close")
            messages.append(app.message.replace(key, "KEY"))
            await pilot.pause()

    drive(make_ctx(tmp_path), run)
    assert messages[0] == messages[1] == "main:KEY is no longer listed"


def test_the_pane_text_is_identical_with_and_without_hidden_tickets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts: dict[bool, list[str]] = {}
    for with_hidden in (False, True):
        world = tmp_path / f"w{with_hidden}"
        world.mkdir()
        monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
        for k in ("AB-1", "AB-2", "AB-3"):
            seed_ok(k, description=f"about {k}")
        add_claim("AB-2")
        add_skip("AB-3")
        add_pin("AB-1", 1)
        if with_hidden:
            tombstone("SECRET-1")
            seed_ok("SECRET-2", title="hidden by config", labels=["x"])
            add_claim("SECRET-2")
            add_pin("SECRET-2", 1)

        async def run(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
            await show_all(app, pilot)
            out = []
            for _ in range(len(app.state.rows)):
                await open_pane(app, pilot)
                await pilot.press("end")
                full = pane_text(app).split("\n")
                body = "\n".join(full[:-1])
                out.append(re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "TS", body))
                await pilot.press("escape")
                await wait_until(app, pilot, lambda: not has_pane(app), "closed")
                await pilot.press("down")
            return out

        ctx = make_ctx(world, config=HIDDEN_CONFIG)
        texts[with_hidden] = drive(ctx, run, size=(100, 70))
    assert len(texts[False]) == 3
    assert texts[False] == texts[True]


# -- hostile text, widths ------------------------------------------------------------------


@pytest.mark.parametrize("width", [200, 80, 30, 20, 10, 5])
def test_every_field_of_a_hostile_ticket_is_printable_at_every_width(
    tmp_path: Path, width: int
) -> None:
    for i, text in enumerate(HOSTILE_TITLES, start=1):
        seed_ok(
            f"AB-{i}",
            title=text,
            description=text * 3,
            labels=[text],
            status={"name": text, "category": "new"},
            priority={"name": text, "rank": 2},
            sprints=[{"id": 1, "name": text, "state": "active", "start": None, "end": None}],
            assignee={"account_id": "x", "display_name": text},
            reporter={"account_id": "y", "display_name": text},
            epic={"key": "EP-1", "title": text},
        )
    add_claim("AB-1", holder="\x1b[31mred‮hold")
    add_pin("AB-2", 1)
    add_skip("AB-3", reason="\x1b]0;pwn\x07")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        seen: list[str] = []
        for _ in range(len(app.state.rows)):
            await open_pane(app, pilot)
            for _ in range(60):
                seen.append(pane_text(app))
                before = app.detail.top  # type: ignore[union-attr]
                await pilot.press("pagedown")
                if app.detail.top == before:  # type: ignore[union-attr]
                    break
            await pilot.press("escape")
            await wait_until(app, pilot, lambda: not has_pane(app), "closed")
            await pilot.press("down")
        return seen

    for text in drive(make_ctx(tmp_path), run, size=(width, 9)):
        for line in text.split("\n"):
            assert len(line) <= width
            assert all(unicodedata.category(c) not in BAD for c in line), repr(line)


def test_markup_looking_text_is_literal_in_the_pane(tmp_path: Path) -> None:
    seed_ok("AB-1", title="[bold red]t[/]", description="[link=http://x]click[/link] {x} $y")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await open_pane(app, pilot)
        return pane_text(app)

    text = drive(make_ctx(tmp_path), run, size=(100, 40))
    assert "[link=http://x]click[/link] {x} $y" in text and "[bold red]t[/]" in text


def test_a_resize_keeps_the_pane_in_range(tmp_path: Path) -> None:
    seed_ok("AB-1", description="\n".join(f"l{i}" for i in range(60)))

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await open_pane(app, pilot)
        await pilot.press("end")
        for size in ((10, 4), (200, 50), (3, 3), (80, 24)):
            await pilot.resize_terminal(*size)
            await idle(app, pilot)
            lines = pane_lines(app)
            assert all(len(x) <= size[0] for x in lines)
            state = app.detail
            assert state is not None and state.top <= max(0, len(state.lines(size[0])))

    drive(make_ctx(tmp_path), run)
