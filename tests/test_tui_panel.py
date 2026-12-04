"""The query panel, the ``/`` filter, the help and the failure paths under the pilot (issue #39)."""

from __future__ import annotations

import stat
import threading
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, Checkbox, Input

from tests.cmdhelpers import write_config
from tests.manualhelpers import CONFIG
from tests.readhelpers import add_claim, seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import active_workers, drive, idle, screen_text, table_lines, wait_until
from ticket_queue import statedir
from ticket_queue.config import load_config
from ticket_queue.exitcodes import TqError
from ticket_queue.tui import bindings, history, screens, snapshot
from ticket_queue.tui.app import BrowseApp
from ticket_queue.tui.screens import FilterScreen, HelpScreen, QueryPanel


def pool() -> None:
    seed_ok("AB-1", title="Fix login", priority={"name": "High", "rank": 1})
    seed_ok("AB-2", title="Add export", priority={"name": "Low", "rank": 4})
    seed_ok("AB-3", title="Docs", labels=["urgent"], priority={"name": "Low", "rank": 4})


def panel_of(app: BrowseApp) -> QueryPanel:
    assert isinstance(app.screen, QueryPanel)
    return app.screen


async def open_panel(app: BrowseApp, pilot: Pilot[Any]) -> QueryPanel:
    await pilot.press("F")
    await wait_until(app, pilot, lambda: isinstance(app.screen, QueryPanel), "the panel")
    return panel_of(app)


async def type_query(app: BrowseApp, pilot: Pilot[Any], panel: QueryPanel, text: str) -> None:
    panel.query_one("#q", Input).value = text
    await idle(app, pilot)
    panel.preview()  # the debounce timer is not waited for
    await wait_until(app, pilot, lambda: bool(panel.counts or panel.error), "the counts")


@pytest.fixture(autouse=True)
def _no_preview_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screens, "PREVIEW_DELAY", 0.001)


def test_the_panel_counts_matches_and_unknowns_as_the_query_is_typed(tmp_path: Path) -> None:
    pool()
    seed_ok("AB-4", incomplete=["priority"])

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        panel = await open_panel(app, pilot)
        out: list[str] = []
        await type_query(app, pilot, panel, "priority = 'low'")
        out.append(panel.counts)
        await type_query(app, pilot, panel, "")
        out.append(panel.counts)
        return out

    low, none = drive(make_ctx(tmp_path), scenario)
    assert low == "matches 2 of 4, 1 unknown"
    assert none == "matches 4 of 4, 0 unknown"


def test_a_bad_query_shows_an_error_and_the_ui_stays_alive(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        await type_query(app, pilot, panel, "status =")
        err = panel.counts
        panel.query_one("#apply", Button).press()
        await idle(app, pilot)
        still_open = isinstance(app.screen, QueryPanel)
        await type_query(app, pilot, panel, "title = 'x\x1b[31m'")
        return [err, still_open, panel.counts]

    err, still_open, control = drive(make_ctx(tmp_path), scenario)
    assert err.startswith("error:") and still_open
    assert control.startswith("error:") and "\x1b" not in control


def test_the_form_writes_the_line_and_the_line_fills_the_form(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        panel.query_one("#f-status", Input).value = "To Do"
        await idle(app, pilot)
        line1 = panel.text
        panel.query_one("#c-blocked", Checkbox).value = True
        await idle(app, pilot)
        line2 = panel.text
        panel.query_one("#q", Input).value = "mine and project = 'ZZ'"
        await idle(app, pilot)
        form = panel.current_form()
        line3 = panel.text  # what the user typed is not rewritten under the cursor
        return [line1, line2, form.flags, form.project, line3]

    line1, line2, flags, project, line3 = drive(make_ctx(tmp_path), scenario)
    assert line1 == "status = 'To Do'"
    assert line2 == "status = 'To Do' AND blocked"
    assert flags == frozenset({"mine"}) and project == "ZZ"
    assert line3 == "mine and project = 'ZZ'"


def test_apply_narrows_the_list_and_saves_the_history_cancel_does_not(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        await type_query(app, pilot, panel, "priority = 'high'")
        await pilot.press("escape")  # cancel from the input? (the Cancel binding)
        await wait_until(app, pilot, lambda: not isinstance(app.screen, QueryPanel), "closed")
        cancelled = (app.request.query, history.load())
        panel = await open_panel(app, pilot)
        await type_query(app, pilot, panel, "priority = 'high'")
        await pilot.press("enter")
        await wait_until(
            app,
            pilot,
            lambda: (
                app.request.query == "priority = 'high'"
                and app.snapshot is not None
                and app.snapshot.matched == 1
            ),
            "applied",
        )
        return [cancelled, screen_text(app), history.load()]

    cancelled, text, saved = drive(make_ctx(tmp_path), scenario)
    assert cancelled == ("", [])
    assert "AB-1" in text and "AB-2" not in text and "query: priority = 'high'" in text
    assert saved == ["priority = 'high'"]


def test_reset_and_reset_to_default(tmp_path: Path) -> None:
    pool()
    ctx = make_ctx(tmp_path, config=CONFIG + "browse:\n  query: \"title = 'Docs'\"\n")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        assert app.request.query == "title = 'Docs'" and app.snapshot.matched == 1  # type: ignore[union-attr]
        panel = await open_panel(app, pilot)
        assert panel.text == "title = 'Docs'"
        out = []
        panel.query_one("#reset", Button).press()
        await idle(app, pilot)
        out.append(panel.text)
        panel.query_one("#q", Input).value = "blocked"
        await idle(app, pilot)
        panel.query_one("#reset-default", Button).press()
        await idle(app, pilot)
        out.append(panel.text)
        return out

    assert drive(ctx, scenario) == ["", "title = 'Docs'"]


def test_presets_edit_the_line_only_outside_a_text_field(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        panel = await open_panel(app, pilot)
        await pilot.press("m")  # focus is in the query line: it is typed
        typed = panel.text
        panel.set_focus(None)
        for key in "mdbc":
            await pilot.press(key)
            typed += "|" + panel.text
        return [typed]

    (typed,) = drive(make_ctx(tmp_path), scenario)
    assert typed == "m|mine|due < 7d|blocked|claimed"


def test_history_is_walked_with_up_and_down(tmp_path: Path) -> None:
    pool()
    history.remember("blocked")
    history.remember("claimed")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        panel = await open_panel(app, pilot)
        out = []
        for key in ("up", "up", "up", "down", "down", "down"):
            await pilot.press(key)
            out.append(panel.text)
        return out

    assert drive(make_ctx(tmp_path), scenario) == [
        "claimed",
        "blocked",
        "blocked",
        "claimed",
        "",  # down from the newest entry returns to the draft (here: empty)
        "",
    ]


def test_history_down_returns_to_the_draft_that_was_being_typed(tmp_path: Path) -> None:
    pool()
    history.remember("blocked")
    history.remember("claimed")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "mine AND pinned"
        await idle(app, pilot)
        out = []
        for key in ("up", "up", "down", "down", "down"):
            await pilot.press(key)
            out.append(panel.text)
        # a new edit starts a new draft
        panel.query_one("#q", Input).value = "skipped"
        await idle(app, pilot)
        for key in ("up", "down"):
            await pilot.press(key)
            out.append(panel.text)
        return out

    assert drive(make_ctx(tmp_path), scenario) == [
        "claimed",
        "blocked",
        "claimed",
        "mine AND pinned",
        "mine AND pinned",
        "claimed",
        "skipped",
    ]


def test_the_panel_lists_each_boards_source_and_scope(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        return list(panel_of_lines(await open_panel(app, pilot)))

    lines = drive(make_ctx(tmp_path), scenario)
    assert lines == [
        "zeta (main) ok: query=mine",
        "mid (main) ok: labels=x",
    ]


def panel_of_lines(panel: QueryPanel) -> list[str]:
    return panel._board_lines()


def test_d_writes_the_default_drop_in_and_the_status_line_names_the_path(tmp_path: Path) -> None:
    pool()
    cfg_path = write_config(tmp_path, CONFIG)
    ctx = make_ctx(tmp_path)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        panel = await open_panel(app, pilot)
        await type_query(app, pilot, panel, "mine ORDER BY age")
        panel.set_focus(None)
        await pilot.press("D")
        await idle(app, pilot)
        await pilot.press("escape")
        await wait_until(app, pilot, lambda: not isinstance(app.screen, QueryPanel), "closed")
        return screen_text(app)

    text = drive(ctx, scenario, size=(260, 30))
    drop = cfg_path.parent / "config.d" / "90-browse-query.yaml"
    assert f"default query written to {drop}" in text
    assert load_config(cfg_path).browse.query == "mine ORDER BY age"
    assert stat.S_IMODE(drop.stat().st_mode) == 0o600


def test_d_with_an_invalid_query_writes_nothing_and_says_why(tmp_path: Path) -> None:
    pool()
    cfg_path = write_config(tmp_path, CONFIG)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        panel = await open_panel(app, pilot)
        await type_query(app, pilot, panel, "status =")
        panel.set_focus(None)
        await pilot.press("D")
        await idle(app, pilot)
        return app.message

    msg = drive(make_ctx(tmp_path), scenario)
    assert msg.startswith("default query not written")
    assert not (cfg_path.parent / "config.d").exists()


def test_the_filter_narrows_and_clears(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        out: list[Any] = []
        await pilot.press("slash")
        await wait_until(app, pilot, lambda: isinstance(app.screen, FilterScreen), "the filter")
        await pilot.press(*"docs")
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: app.request.quick == "docs", "the filter applied")
        out.append(screen_text(app))
        await pilot.press("slash")
        await wait_until(app, pilot, lambda: isinstance(app.screen, FilterScreen), "the filter")
        await pilot.press("escape")  # cancel: unchanged
        await wait_until(app, pilot, lambda: not isinstance(app.screen, FilterScreen), "closed")
        out.append(app.request.quick)
        await pilot.press("slash")
        await wait_until(app, pilot, lambda: isinstance(app.screen, FilterScreen), "the filter")
        app.screen.query_one(Input).value = ""
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: app.request.quick == "", "the filter cleared")
        out.append(screen_text(app))
        return out

    narrowed, kept, cleared = drive(make_ctx(tmp_path), scenario)
    assert "AB-3" in narrowed and "AB-1" not in narrowed and "filter: docs" in narrowed
    assert kept == "docs"
    assert "AB-1" in cleared and "filter:" not in cleared


def test_the_filter_text_is_data_never_query_syntax(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        out = []
        for text in ("' OR claimed OR '", "\\", "%", "x" * 500):
            await pilot.press("slash")
            await wait_until(app, pilot, lambda: isinstance(app.screen, FilterScreen), "the filter")
            app.screen.query_one(Input).value = text
            await pilot.press("enter")
            await wait_until(app, pilot, lambda: not isinstance(app.screen, FilterScreen), "closed")
            await idle(app, pilot)
            out.append(app.message)
        return out

    messages = drive(make_ctx(tmp_path), scenario)
    # a pattern over 64 characters is refused with a message; nothing else is an error
    assert messages[:3] == ["", "", ""] and messages[3] != ""


def test_every_binding_has_a_help_row_and_the_help_prints_them(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        await pilot.press("question_mark")
        await wait_until(app, pilot, lambda: isinstance(app.screen, HelpScreen), "the help")
        shown = [
            "".join(s.text for s in app.screen.query_one("#help").render_line(y))  # type: ignore[attr-defined]
            for y in range(120)
        ]
        await pilot.press("escape")
        await wait_until(app, pilot, lambda: not isinstance(app.screen, HelpScreen), "closed")
        return shown

    shown = "\n".join(drive(make_ctx(tmp_path), scenario, size=(100, 90)))
    for b in bindings.BINDINGS:
        assert b.shown in shown and b.help in shown


def declared(cls: Any) -> set[tuple[str, str]]:
    return {(b.key, b.action) for b in cls.BINDINGS}


def test_the_screens_declare_exactly_the_keys_of_the_table() -> None:
    expected = {
        ctx: {(k, a) for k, a in bindings.keys_for(ctx)}
        for ctx in (
            bindings.LIST,
            bindings.DETAIL,
            bindings.PANEL,
            bindings.ANY,
            bindings.HELP,
            bindings.CONFIRM,
            bindings.VIEWS,
            bindings.NAME,
        )
    }
    assert declared(screens.ListScreen) == expected[bindings.LIST]
    assert declared(screens.DetailScreen) == expected[bindings.DETAIL]
    assert declared(screens.QueryPanel) == expected[bindings.PANEL]
    assert declared(screens.HelpScreen) == expected[bindings.HELP]
    assert declared(screens.ConfirmScreen) == expected[bindings.CONFIRM]
    assert declared(screens.ViewsScreen) == expected[bindings.VIEWS]
    assert declared(screens.NamePrompt) == expected[bindings.NAME]
    assert declared(BrowseApp) == expected[bindings.ANY]


def test_every_action_of_the_table_exists_on_its_screen() -> None:
    owners = {
        bindings.LIST: screens.ListScreen,
        bindings.DETAIL: screens.DetailScreen,
        bindings.PANEL: screens.QueryPanel,
        bindings.ANY: BrowseApp,
        bindings.HELP: screens.HelpScreen,
        bindings.CONFIRM: screens.ConfirmScreen,
        bindings.VIEWS: screens.ViewsScreen,
        bindings.NAME: screens.NamePrompt,
    }
    for b in bindings.BINDINGS:
        name = b.action.split("(")[0]
        assert hasattr(owners[b.context], f"action_{name}"), b


def test_a_read_that_fails_keeps_the_ui_and_the_last_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool()
    real = snapshot.load
    mode: dict[str, Exception | None] = {"fail": None}

    def flaky(ctx: Any, request: Any, now: Any = None) -> Any:
        if mode["fail"] is not None:
            raise mode["fail"]
        return real(ctx, request, now)

    monkeypatch.setattr(snapshot, "load", flaky)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        out = []
        for exc in (
            TqError("unavailable", "the store is busy \x1b[31m now", reason="contended"),
            RuntimeError("boom \x1b]0;x\x07"),
        ):
            mode["fail"] = exc
            app.reload()
            await wait_until(app, pilot, lambda: app.message != "", "the error")
            out.append(screen_text(app))
            mode["fail"] = None
            app.reload()
            await wait_until(app, pilot, lambda: app.message == "", "recovery")
        return out

    busy, internal = drive(make_ctx(tmp_path), scenario)
    assert "the store is busy" in busy and "\x1b" not in busy and "AB-1" in busy
    assert "internal error (RuntimeError)" in internal and "boom" not in internal


def test_an_older_answer_never_replaces_a_newer_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool()
    real = snapshot.load
    gate = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow(ctx: Any, request: Any, now: Any = None) -> Any:
        snap = real(ctx, request, now)
        if request.quick == "login":  # the old request: answers late
            calls.append("old-read")
            gate.set()
            release.wait(60)
        return snap

    monkeypatch.setattr(snapshot, "load", slow)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        import dataclasses

        app.reload(dataclasses.replace(app.request, quick="login"))
        await wait_until(app, pilot, gate.is_set, "the old read")
        app.reload(dataclasses.replace(app.request, quick="docs"))
        release.set()
        await wait_until(app, pilot, lambda: not active_workers(app), "the workers")
        return [app.request.quick, screen_text(app)]

    quick, text = drive(make_ctx(tmp_path), scenario)
    assert quick == "docs" and "AB-3" in text and "AB-1" not in text and calls == ["old-read"]


def test_the_automatic_refresh_rereads_the_store_and_keeps_the_cursor(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        await pilot.press("down")
        ref = app.state.current_ref
        seed_ok("AB-9", title="Appeared later")
        await wait_until(app, pilot, lambda: app.snapshot.universe == 4, "the timer's read")  # type: ignore[union-attr]
        return [str(ref == app.state.current_ref), screen_text(app)]

    same, text = drive(make_ctx(tmp_path), scenario, interval=0.05)
    assert same == "True" and "Appeared later" in text


def test_a_redraw_after_the_screen_widgets_are_gone_is_ignored(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        main = app.main
        assert main is not None
        await main.query("TextBar").remove()  # what a quit leaves behind for a late tick
        app.redraw()

    drive(make_ctx(tmp_path), scenario)


def test_focus_selects_the_ticket_and_falls_back_to_all_tickets(tmp_path: Path) -> None:
    pool()
    seed_ok("AB-5", title="Claimed one")
    add_claim("AB-5")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        return [app.state.current_ref, app.request.show_all]

    assert drive(make_ctx(tmp_path), scenario, focus="AB-2") == ["main:AB-2", False]
    assert drive(make_ctx(tmp_path), scenario, focus="main:AB-5") == ["main:AB-5", True]

    async def missing(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await wait_until(app, pilot, lambda: app.message != "", "the message")
        return app.message

    assert drive(make_ctx(tmp_path), missing, focus="ZZ-1") == "ZZ-1 is not in the list"


def test_an_invalid_default_query_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    pool()
    ctx = make_ctx(tmp_path, config=CONFIG + 'browse:\n  query: "title = "\n')

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        return screen_text(app)

    # the warning stays in the status line after the first good read; the list shows everything
    text = drive(ctx, scenario)
    assert "AB-1" in text and "AB-3" in text and "browse.query was not applied" in text
    assert "(none: ranked order)" in text


def test_the_history_is_isolated_in_the_test_state_directory(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> None:
        panel = await open_panel(app, pilot)
        await type_query(app, pilot, panel, "blocked")
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: app.request.query == "blocked", "applied")

    drive(make_ctx(tmp_path), scenario)
    assert (statedir.state_directory() / "browse-history").read_text() == "blocked\n"
    assert str(statedir.state_directory()).startswith(str(Path(tmp_path).parent))


def test_table_lines_never_exceed_the_terminal_width(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        return table_lines(app)

    assert {len(line) for line in drive(make_ctx(tmp_path), scenario, size=(33, 7))} == {33}


async def _form_state(panel: QueryPanel) -> list[Any]:
    ids = [f"#f-{n}" for n, _ in screens.FORM_INPUTS]
    return [
        [panel.query_one(i, Input).disabled for i in ids],
        [panel.query_one(f"#c-{f}", Checkbox).disabled for f in (*queryform_flags(), "desc")],
        [panel.query_one(i, Input).value for i in ids],
    ]


def queryform_flags() -> tuple[str, ...]:
    from ticket_queue.tui import queryform

    return queryform.FLAGS


@pytest.mark.parametrize("text", ["mine OR blocked ORDER BY score", "status IN ('a','b')"])
def test_a_query_the_form_cannot_show_disables_and_clears_the_form(
    tmp_path: Path, text: str
) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        panel.query_one("#f-status", Input).value = "To Do"
        await idle(app, pilot)
        panel.query_one("#q", Input).value = text
        await idle(app, pilot)
        state = await _form_state(panel)
        # a form edit (the widget is disabled for the user; set it from code as a stale event)
        panel.query_one("#f-project", Input).value = "ZZ"
        panel.query_one("#c-blocked", Checkbox).value = True
        await idle(app, pilot)
        return [state, panel.text, panel.query_one("#form-note").display]

    state, line, note = drive(make_ctx(tmp_path), scenario)
    assert all(state[0]) and all(state[1]) and state[2] == [""] * 7
    assert line == text and note  # the line is untouched and the note says why


def test_the_d_preset_disables_the_form_and_a_simple_query_enables_it_again(
    tmp_path: Path,
) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        panel.set_focus(None)
        await pilot.press("d")
        await idle(app, pilot)
        after_d = await _form_state(panel)
        line_d = panel.text
        panel.query_one("#f-project", Input).value = "ZZ"  # cannot rewrite the line
        await idle(app, pilot)
        kept = panel.text
        panel.query_one("#q", Input).value = "status = 'Done'"
        await idle(app, pilot)
        again = await _form_state(panel)
        panel.query_one("#f-project", Input).value = "ZZ"
        await idle(app, pilot)
        return [after_d, line_d, kept, again, panel.text]

    after_d, line_d, kept, again, final = drive(make_ctx(tmp_path), scenario)
    assert all(after_d[0]) and line_d == "due < 7d" and kept == "due < 7d"
    assert not any(again[0]) and again[2][2] == "Done"
    assert final == "project = 'ZZ' AND status = 'Done'"
