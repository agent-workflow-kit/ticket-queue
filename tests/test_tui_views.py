"""Saved named views in the TUI under the pilot (issue #45)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import Input

from tests.manualhelpers import CONFIG
from tests.readhelpers import seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import drive, idle, screen_text, table_lines, wait_until
from ticket_queue.tui import bindings, screens, viewfile
from ticket_queue.tui.app import BrowseApp
from ticket_queue.tui.screens import NamePrompt, QueryPanel, ViewsScreen

VIEWS = (
    "views:\n"
    "  - {name: Urgent, query: \"labels = 'urgent'\"}\n"
    "  - {name: Low, query: \"priority = 'low' ORDER BY key\"}\n"
)


@pytest.fixture(autouse=True)
def _no_preview_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screens, "PREVIEW_DELAY", 0.001)


def pool() -> None:
    seed_ok("AB-1", title="Fix login", priority={"name": "High", "rank": 1})
    seed_ok("AB-2", title="Add export", priority={"name": "Low", "rank": 4})
    seed_ok("AB-3", title="Docs", labels=["urgent"], priority={"name": "Low", "rank": 4})


def ctx_with(tmp_path: Path, extra: str = VIEWS) -> Any:
    return make_ctx(tmp_path, config=CONFIG + extra)


def own_file(tmp_path: Path) -> Path:
    return tmp_path / "config.d" / viewfile.NAME


def picker_text(app: BrowseApp) -> str:
    screen = app.screen
    assert isinstance(screen, ViewsScreen)
    lines = screen.query_one("#list").lines  # type: ignore[attr-defined]
    return "\n".join([*lines, screen.message])


async def open_panel(app: BrowseApp, pilot: Pilot[Any]) -> QueryPanel:
    await pilot.press("F")
    await wait_until(app, pilot, lambda: isinstance(app.screen, QueryPanel), "the panel")
    assert isinstance(app.screen, QueryPanel)
    app.screen.set_focus(None)  # the panel's own keys act while no text field has the focus
    return app.screen


async def open_picker(app: BrowseApp, pilot: Pilot[Any]) -> ViewsScreen:
    await open_panel(app, pilot)
    await pilot.press("v")
    await wait_until(app, pilot, lambda: isinstance(app.screen, ViewsScreen), "the picker")
    assert isinstance(app.screen, ViewsScreen)
    return app.screen


async def save_as(app: BrowseApp, pilot: Pilot[Any], panel: QueryPanel, name: str) -> None:
    await pilot.press("s")
    await wait_until(app, pilot, lambda: isinstance(app.screen, NamePrompt), "the name prompt")
    app.screen.query_one("#name", Input).value = name
    await pilot.press("enter")
    await wait_until(app, pilot, lambda: not isinstance(app.screen, NamePrompt), "prompt closed")


# -- apply ---------------------------------------------------------------------------------


def test_the_picker_lists_the_views_and_enter_applies_the_highlighted_one(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        picker = await open_picker(app, pilot)
        listed = picker_text(app)
        await pilot.press("down")
        await pilot.press("enter")
        await wait_until(
            app,
            pilot,
            lambda: (
                not isinstance(app.screen, ViewsScreen | QueryPanel)
                and app.request.query == "priority = 'low' ORDER BY key"
            ),
            "the view applied",
        )
        await wait_until(
            app, pilot, lambda: app.snapshot is not None and app.snapshot.matched == 2, "matched"
        )
        return [picker.cursor, listed, [r.key for r in app.state.rows]]

    cursor, listed, keys = drive(ctx_with(tmp_path), scenario)
    assert cursor == 1
    assert "> Urgent: labels = 'urgent'" in listed and "  Low: priority = 'low'" in listed
    assert keys == ["AB-2", "AB-3"]


def test_a_view_applies_the_same_way_as_typing_its_query(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        await open_picker(app, pilot)
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: app.request.query == "labels = 'urgent'", "applied")
        await idle(app, pilot)
        via_view = ([r.key for r in app.state.rows], screen_text(app))
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "labels = 'urgent'"
        await pilot.press("enter")
        await idle(app, pilot)
        return [via_view[0], [r.key for r in app.state.rows], via_view[1] == screen_text(app)]

    via_view, typed, same = drive(ctx_with(tmp_path), scenario)
    assert via_view == typed == ["AB-3"] and same


def test_the_picker_works_without_any_views(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        await open_picker(app, pilot)
        text = picker_text(app)
        await pilot.press("enter")
        await pilot.press("r")
        await pilot.press("x")
        after = picker_text(app)
        await pilot.press("escape")
        await wait_until(app, pilot, lambda: isinstance(app.screen, QueryPanel), "back")
        return [text, after, app.request.query]

    text, after, query = drive(ctx_with(tmp_path, ""), scenario)
    assert "no saved views" in text
    assert "there is no view to delete" in after
    assert query == ""


# -- save ----------------------------------------------------------------------------------


def test_save_writes_only_the_own_dropin_and_the_view_shows_up(tmp_path: Path) -> None:
    pool()
    main = tmp_path / "config.yaml"

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "blocked ORDER BY score DESC"
        await idle(app, pilot)
        panel.set_focus(None)
        before = main.read_bytes()
        await save_as(app, pilot, panel, "Stuck work")
        message = app.message
        await open_picker(app, pilot)
        return [message, picker_text(app), before == main.read_bytes()]

    message, listed, main_untouched = drive(ctx_with(tmp_path, ""), scenario)
    assert message == "view 'Stuck work' saved"
    assert "Stuck work: blocked ORDER BY score DESC" in listed
    assert main_untouched
    assert own_file(tmp_path).exists()
    assert sorted(p.name for p in (tmp_path / "config.d").iterdir()) == [
        ".50-views.lock",
        "50-views.yaml",
    ]


def test_a_saved_view_survives_a_restart(tmp_path: Path) -> None:
    pool()

    async def first(app: BrowseApp, pilot: Pilot[Any]) -> None:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "mine"
        await idle(app, pilot)
        panel.set_focus(None)
        await save_as(app, pilot, panel, "Mine")

    drive(ctx_with(tmp_path, ""), first)

    async def second(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await open_picker(app, pilot)
        return picker_text(app)

    assert "> Mine: mine" in drive(ctx_with(tmp_path, ""), second)


@pytest.mark.parametrize("name", ["", "a/b", "a\x1b[31m", "x" * 41, "Urgent", "URGENT"])
def test_a_bad_or_duplicate_name_is_refused_with_a_message_and_nothing_is_written(
    tmp_path: Path, name: str
) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "mine"
        await idle(app, pilot)
        panel.set_focus(None)
        await save_as(app, pilot, panel, name)
        return app.message

    message = drive(ctx_with(tmp_path), scenario)
    assert message.startswith("view not saved: ")
    assert "\x1b" not in message
    assert not own_file(tmp_path).exists()


def test_a_bad_query_cannot_be_saved(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "status ="
        await idle(app, pilot)
        panel.set_focus(None)
        await pilot.press("s")
        await idle(app, pilot)
        still_panel = isinstance(app.screen, QueryPanel)
        panel.query_one("#q", Input).value = ""
        await idle(app, pilot)
        await pilot.press("s")
        await idle(app, pilot)
        return [still_panel, isinstance(app.screen, QueryPanel), panel.counts]

    first, second, _ = drive(ctx_with(tmp_path, ""), scenario)
    assert first and second  # no name prompt opened either time
    assert not own_file(tmp_path).exists()


def test_save_is_refused_when_the_views_file_does_not_parse(tmp_path: Path) -> None:
    pool()
    d = tmp_path / "config.d"
    d.mkdir(mode=0o700)
    # a file the loader reads (a valid empty one) that becomes unparsable before the write
    own = d / viewfile.NAME
    own.write_text("views: []\n")
    own.chmod(0o600)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "mine"
        await idle(app, pilot)
        panel.set_focus(None)
        own.write_text("views: [broken\n")
        await save_as(app, pilot, panel, "v")
        return app.message

    message = drive(ctx_with(tmp_path, ""), scenario)
    assert message.startswith("view not saved: ") and "not changed" in message
    assert own.read_text() == "views: [broken\n"


# -- rename and delete ---------------------------------------------------------------------


def test_rename_and_delete_of_a_view_in_the_own_file(tmp_path: Path) -> None:
    pool()
    d = tmp_path / "config.d"
    d.mkdir(mode=0o700)
    own_file(tmp_path).write_text(
        "views:\n  - {name: One, query: mine}\n  - {name: Two, query: blocked}\n"
    )
    own_file(tmp_path).chmod(0o600)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        picker = await open_picker(app, pilot)
        out = []
        await pilot.press("r")
        await wait_until(app, pilot, lambda: isinstance(app.screen, NamePrompt), "prompt")
        assert app.screen.query_one("#name", Input).value == "One"
        app.screen.query_one("#name", Input).value = "Uno"
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: isinstance(app.screen, ViewsScreen), "picker")
        out.append(picker_text(app))
        await pilot.press("x")  # asks
        out.append(picker.message)
        await pilot.press("n")  # any other key keeps it
        out.append(picker.message)
        await pilot.press("x")
        await pilot.press("y")
        await idle(app, pilot)
        out.append(picker_text(app))
        out.append(own_file(tmp_path).read_text())
        return out

    renamed, asks, kept, deleted, text = drive(ctx_with(tmp_path, ""), scenario)
    assert "> Uno: mine" in renamed and "view 'One' renamed to 'Uno'" in renamed
    assert "delete the view 'Uno'?" in asks
    assert kept == "kept"
    assert "Uno:" not in deleted and "> Two: blocked" in deleted and "deleted" in deleted
    assert "Two" in text and "Uno" not in text


def test_y_without_a_pending_delete_deletes_nothing(tmp_path: Path) -> None:
    pool()
    d = tmp_path / "config.d"
    d.mkdir(mode=0o700)
    own_file(tmp_path).write_text("views:\n  - {name: One, query: mine}\n")
    own_file(tmp_path).chmod(0o600)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await open_picker(app, pilot)
        await pilot.press("y")
        await idle(app, pilot)
        return picker_text(app)

    assert "> One: mine" in drive(ctx_with(tmp_path, ""), scenario)


def test_a_view_of_another_file_cannot_be_renamed_or_deleted_and_the_files_stay(
    tmp_path: Path,
) -> None:
    pool()
    main = tmp_path / "config.yaml"

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        picker = await open_picker(app, pilot)
        before = main.read_bytes()
        await pilot.press("r")
        await wait_until(app, pilot, lambda: isinstance(app.screen, NamePrompt), "prompt")
        app.screen.query_one("#name", Input).value = "Renamed"
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: isinstance(app.screen, ViewsScreen), "picker")
        renamed = picker.message
        await pilot.press("x")
        await pilot.press("y")
        await idle(app, pilot)
        return [renamed, picker.message, before == main.read_bytes(), picker_text(app)]

    renamed, deleted, untouched, text = drive(ctx_with(tmp_path), scenario)
    assert renamed == "not renamed: config.yaml defines it; edit that file"
    assert deleted == "not deleted: config.yaml defines it; edit that file"
    assert untouched and "Urgent" in text
    assert not (tmp_path / "config.d").exists()


def test_renaming_to_a_name_another_file_has_is_refused(tmp_path: Path) -> None:
    pool()
    d = tmp_path / "config.d"
    d.mkdir(mode=0o700)
    own_file(tmp_path).write_text("views:\n  - {name: Mine, query: mine}\n")
    own_file(tmp_path).chmod(0o600)

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        picker = await open_picker(app, pilot)
        await pilot.press("down", "down")  # Urgent, Low, then Mine of the own file
        assert picker.names[picker.cursor] == "Mine"
        await pilot.press("r")
        await wait_until(app, pilot, lambda: isinstance(app.screen, NamePrompt), "prompt")
        app.screen.query_one("#name", Input).value = "urgent"
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: isinstance(app.screen, ViewsScreen), "picker")
        return picker.message

    assert (
        drive(ctx_with(tmp_path), scenario) == "not renamed: a view with this name already exists"
    )


# -- invalid views ---------------------------------------------------------------------------


def test_an_invalid_view_is_skipped_with_one_note_and_browse_works(tmp_path: Path) -> None:
    pool()
    extra = (
        "views:\n  - {name: Good, query: mine}\n  - {name: 'bad/name', query: mine}\n"
        "  - {name: Worse, query: 'status ='}\n  - 7\n"
    )

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        message = app.message
        keys = [r.key for r in app.state.rows]
        await open_picker(app, pilot)
        return [message, keys, picker_text(app), "\n" in message]

    message, keys, listed, multiline = drive(ctx_with(tmp_path, extra), scenario)
    assert message.startswith("views: skipped 3: config.yaml views[2]:")
    assert not multiline and keys == ["AB-1", "AB-2", "AB-3"]
    assert "> Good: mine" in listed and "bad/name" not in listed.split("note:")[0]
    assert listed.count("note: ") == 3


def test_a_views_value_of_the_wrong_type_does_not_stop_browse(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        return [app.message, [r.key for r in app.state.rows]]

    message, keys = drive(ctx_with(tmp_path, "views: nonsense\n"), scenario)
    assert message == "views: skipped 1: config.yaml: views must be a list"
    assert keys == ["AB-1", "AB-2", "AB-3"]


def test_hostile_text_in_a_view_never_reaches_the_screen_raw(tmp_path: Path) -> None:
    pool()
    extra = 'views:\n  - {name: "bad\\e[2Jname", query: mine}\n  - {name: ok, query: mine}\n'

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await open_picker(app, pilot)
        return app.message + picker_text(app)

    assert "\x1b" not in drive(ctx_with(tmp_path, extra), scenario)


# -- hidden tickets ----------------------------------------------------------------------------


def test_a_view_whose_query_matches_a_hidden_ticket_shows_nothing_extra(tmp_path: Path) -> None:
    pool()
    seed_ok("SECRET-1", title="classified plan", priority={"name": "Low", "rank": 4})
    extra = (
        "hidden:\n  projects: [SECRET]\n"
        "views:\n"
        "  - {name: Everything, query: \"text LIKE '%classified%' OR priority = 'low'\"}\n"
        "  - {name: Direct, query: \"project = 'SECRET'\"}\n"
    )

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[Any]:
        await open_picker(app, pilot)
        await pilot.press("enter")
        await wait_until(
            app, pilot, lambda: app.request.query.startswith("text LIKE"), "first view applied"
        )
        await idle(app, pilot)
        first = ([r.key for r in app.state.rows], "\n".join(table_lines(app)), app.snapshot.matched)  # type: ignore[union-attr]
        await open_picker(app, pilot)
        await pilot.press("down")
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: app.request.query == "project = 'SECRET'", "second")
        await idle(app, pilot)
        second = ([r.key for r in app.state.rows], "\n".join(table_lines(app)))
        return [first, second]

    first, second = drive(ctx_with(tmp_path, extra), scenario)
    assert first[0] == ["AB-2", "AB-3"] and first[2] == 2
    assert "SECRET" not in first[1] and "classified" not in first[1]
    assert second[0] == [] and "SECRET" not in second[1] and "classified" not in second[1]


# -- keys ------------------------------------------------------------------------------------


def test_no_context_binds_one_key_to_two_actions() -> None:
    seen: dict[tuple[str, str], str] = {}
    for b in bindings.BINDINGS:
        for key in b.keys:
            action = seen.setdefault((b.context, key), b.action)
            assert action == b.action, f"{b.context}: {key} is bound to {action} and {b.action}"


def test_the_new_keys_collide_with_no_key_that_works_in_the_same_screens() -> None:
    def keys(context: str) -> set[str]:
        return {k for b in bindings.BINDINGS if b.context == context for k in b.keys}

    # the panel's new keys against the panel's own, the app-wide ones and the list's (which the
    # panel covers while open, so a clash would be a trap on the way back)
    new = {"v", "s"}
    assert new <= keys(bindings.PANEL)
    old_panel = keys(bindings.PANEL) - new
    assert not new & old_panel
    assert not new & keys(bindings.ANY)
    # the picker's keys against the app-wide keys: only ``q`` (it closes the picker, as in the help)
    assert keys(bindings.VIEWS) & keys(bindings.ANY) == {"q"}
    assert keys(bindings.NAME) == {"escape"}


def test_the_help_lists_the_view_keys(tmp_path: Path) -> None:
    text = "\n".join(bindings.help_lines())
    assert "Saved views picker" in text and "View name prompt" in text
    assert "save the query line as a named view" in text
    assert "50-views.yaml" in text


def test_the_help_screen_shows_the_view_rows(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await pilot.press("question_mark")
        await wait_until(app, pilot, lambda: isinstance(app.screen, screens.HelpScreen), "help")
        return "\n".join(app.screen.query_one("#help").lines)  # type: ignore[attr-defined]

    shown = drive(ctx_with(tmp_path, ""), scenario, size=(120, 90))
    assert "saved views: pick one to apply, rename or delete" in shown


def test_the_hidden_check_can_fail_without_the_hidden_rule(tmp_path: Path) -> None:
    """The control of the test above: with no ``hidden`` rule the same view does list the ticket."""
    pool()
    seed_ok("SECRET-1", title="classified plan", priority={"name": "Low", "rank": 4})
    extra = "views:\n  - {name: Direct, query: \"project = 'SECRET'\"}\n"

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        await open_picker(app, pilot)
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: app.request.query == "project = 'SECRET'", "applied")
        await idle(app, pilot)
        return [r.key for r in app.state.rows]

    assert drive(ctx_with(tmp_path, extra), scenario) == ["SECRET-1"]


def other_drop(tmp_path: Path, name: str, text: str) -> None:
    d = tmp_path / "config.d"
    d.mkdir(mode=0o700, exist_ok=True)
    (d / name).write_text(text)
    (d / name).chmod(0o600)


def test_a_save_that_another_file_shadows_meanwhile_is_not_reported_as_saved(
    tmp_path: Path,
) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> list[str]:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "mine"
        await idle(app, pilot)
        panel.set_focus(None)
        # a view of this name appears in an earlier file after the app loaded its views
        other_drop(tmp_path, "10-late.yaml", "views:\n  - {name: Late, query: blocked}\n")
        await save_as(app, pilot, panel, "late")
        return [app.message]

    (message,) = drive(ctx_with(tmp_path, ""), scenario)
    assert "saved but not active" in message


def test_a_rename_that_another_file_shadows_is_not_reported_as_renamed(tmp_path: Path) -> None:
    pool()
    other_drop(tmp_path, "50-views.yaml", "views:\n  - {name: One, query: mine}\n")

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        await open_picker(app, pilot)
        other_drop(tmp_path, "10-late.yaml", "views:\n  - {name: Uno, query: blocked}\n")
        await pilot.press("r")
        await wait_until(app, pilot, lambda: isinstance(app.screen, NamePrompt), "prompt")
        app.screen.query_one("#name", Input).value = "Uno"
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: isinstance(app.screen, ViewsScreen), "picker")
        return picker_text(app)

    assert "renamed to 'Uno' but not active" in drive(ctx_with(tmp_path, ""), scenario)


def test_a_save_whose_reload_fails_says_so(tmp_path: Path) -> None:
    pool()

    async def scenario(app: BrowseApp, pilot: Pilot[Any]) -> str:
        panel = await open_panel(app, pilot)
        panel.query_one("#q", Input).value = "mine"
        await idle(app, pilot)
        panel.set_focus(None)
        other_drop(tmp_path, "51-broken.yaml", "views: [unclosed\n")
        await save_as(app, pilot, panel, "Fine")
        return app.message

    message = drive(ctx_with(tmp_path, ""), scenario)
    assert "not active" in message and "reloaded" in message
    assert "Fine" in own_file(tmp_path).read_text()
