"""The action keys in the running app (issue #41): keys, notes, dialog, opener, ``S``, races."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from tests.claimhelpers import good, live
from tests.fakes import FakeBins
from tests.manualhelpers import CONFIG, dump, events, pin_rows
from tests.openerhelpers import FakeOpener
from tests.readhelpers import add_claim, add_skip, seed_ok, sql
from tests.tuihelpers import HOSTILE_TITLES, make_ctx
from tests.tuipilot import drive, has_pane, idle, poll_until, screen_text, wait_until
from ticket_queue import cli, gateway
from ticket_queue.cli import Context, Outcome
from ticket_queue.tui import actions, opener
from ticket_queue.tui.app import BrowseApp
from ticket_queue.tui.screens import ConfirmScreen


async def acted(app: BrowseApp, pilot: Pilot[Any], *keys: str) -> None:
    """Press ``keys`` and wait for the action they started to finish."""
    before = app.actions_done
    await pilot.press(*keys)
    await wait_until(app, pilot, lambda: app.actions_done > before, "the action")


def hiding(tmp_path: Path) -> Context:
    """A context of the same world whose config hides the project of ``AB-*``."""
    (tmp_path / "h").mkdir(exist_ok=True)
    return make_ctx(tmp_path / "h", config=CONFIG + "hidden:\n  projects: [AB]\n")


def status(app: BrowseApp) -> str:
    return app.message


def test_p_pins_the_highlighted_ticket_and_the_row_shows_it(tmp_path: Path) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("down")
        await acted(app, pilot, "p")
        assert status(app) == "pinned main:AB-2 at position 1"
        await wait_until(app, pilot, lambda: any(r.pinned for r in app.state.rows), "reloaded")
        assert "pinned main:AB-2" in screen_text(app)
        await acted(app, pilot, "p")
        assert status(app) == "unpinned main:AB-2" and pin_rows() == []

    drive(make_ctx(tmp_path), run)


def test_k_and_j_move_in_the_pin_list(tmp_path: Path) -> None:
    for k in ("AB-1", "AB-2"):
        seed_ok(k)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await acted(app, pilot, "p")  # the first row
        await pilot.press("down")
        await acted(app, pilot, "p")
        await wait_until(app, pilot, lambda: all(r.pinned for r in app.state.rows), "both pinned")
        cursor_ref = app.state.current_ref
        assert cursor_ref is not None
        await acted(app, pilot, "K")
        assert status(app).startswith("moved ")
        assert [k for _, k, _ in pin_rows()] == moved_up(cursor_ref)
        await acted(app, pilot, "J")
        assert status(app).startswith("moved ")
        assert [k for _, k, _ in pin_rows()] == ["AB-1", "AB-2"]

    def moved_up(ref: str) -> list[str]:
        key = ref.partition(":")[2]
        return [key, *(k for k in ("AB-1", "AB-2") if k != key)]

    drive(make_ctx(tmp_path), run)
    assert [k for _, k, _ in pin_rows()] == ["AB-1", "AB-2"]


def test_x_skips_and_unskips(tmp_path: Path) -> None:
    seed_ok("AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await acted(app, pilot, "x")
        assert status(app) == "skipped main:AB-1 (until unskip)"
        await pilot.press("a")  # a skipped ticket leaves the default list: show everything
        await wait_until(app, pilot, lambda: any(r.skipped for r in app.state.rows), "skipped row")
        await acted(app, pilot, "x")
        assert status(app) == "unskipped main:AB-1"

    drive(make_ctx(tmp_path), run)
    assert sql("SELECT 1 FROM skips") == []
    assert [e["actor_source"] for e in events("skip", "unskip")] == ["tui", "tui"]


def test_c_and_u_claim_and_release_with_the_browse_holder(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    ctx = make_ctx(tmp_path)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await acted(app, pilot, "c")
        assert status(app).startswith("claimed main:AB-1 until ")
        assert sql("SELECT holder FROM claims") == [(f"browse:{ctx.cfg.me_name}",)]
        await wait_until(app, pilot, lambda: app.state.rows[0].claimed, "claimed row")
        await acted(app, pilot, "u")
        assert status(app) == "released main:AB-1"

    drive(ctx, run)
    assert sql("SELECT 1 FROM claims") == []


def test_u_on_another_holders_claim_says_so_and_changes_nothing(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")
    before = dump()

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await acted(app, pilot, "u")
        assert "another holder" in status(app)

    drive(make_ctx(tmp_path), run)
    assert dump() == before


# -- U ---------------------------------------------------------------------------------------


def test_u_capital_asks_first_and_n_keeps_the_claim(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1", labels=["run=7"])
    before = dump()

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await pilot.press("U")
        await poll_until(lambda: isinstance(app.screen, ConfirmScreen), "the dialog")
        text = "\n".join(app.screen.shown_lines)  # type: ignore[attr-defined]
        assert "agent-1" in text and "run=7" in text and "main:AB-1" in text
        await pilot.press("n")
        await wait_until(app, pilot, lambda: not isinstance(app.screen, ConfirmScreen), "closed")
        assert status(app) == "kept the claim" and not app._acting

    drive(make_ctx(tmp_path), run)
    assert dump() == before


@pytest.mark.parametrize("key", ["escape", "enter", "space", "x", "p", "S"])
def test_only_y_confirms_the_force_release(tmp_path: Path, key: str) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await pilot.press("U")
        await poll_until(lambda: isinstance(app.screen, ConfirmScreen), "the dialog")
        await pilot.press(key)
        await idle(app, pilot)
        assert sql("SELECT holder FROM claims") == [("agent-1",)]

    drive(make_ctx(tmp_path), run)


def test_y_force_releases_any_claim(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await pilot.press("U")
        await poll_until(lambda: isinstance(app.screen, ConfirmScreen), "the dialog")
        before = app.actions_done
        await pilot.press("y")
        await wait_until(app, pilot, lambda: app.actions_done > before, "the release")
        assert status(app) == "force-released main:AB-1 (was held by agent-1)"
        assert app._acting is False

    drive(make_ctx(tmp_path), run)
    assert sql("SELECT 1 FROM claims") == []
    (rec,) = events("release")
    assert rec["forced"] is True and rec["actor_source"] == "tui"


def test_u_capital_without_a_claim_opens_no_dialog(tmp_path: Path) -> None:
    seed_ok("AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await acted(app, pilot, "U")
        assert not isinstance(app.screen, ConfirmScreen)
        assert status(app) == "main:AB-1 is not claimed"

    drive(make_ctx(tmp_path), run)


def test_the_force_argument_is_unreachable_from_flags_config_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TICKET_QUEUE_BROWSE__FORCE", "1")
    from ticket_queue.exitcodes import TqError

    with pytest.raises(TqError):
        make_ctx(tmp_path)  # an unknown TICKET_QUEUE_ variable is refused outright
    monkeypatch.delenv("TICKET_QUEUE_BROWSE__FORCE")
    ctx = make_ctx(tmp_path)
    assert getattr(ctx.args, "force", False) is False
    # the only caller that passes force=True is force_release, which needs the dialog's ClaimInfo
    import inspect

    from ticket_queue.tui import actions

    source = inspect.getsource(actions)
    assert source.count("force=True") == 1


# -- double press, races -----------------------------------------------------------------------


def test_a_second_key_while_an_action_runs_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    gate, entered = threading.Event(), threading.Event()
    calls: list[str] = []
    original = cli.HANDLERS["pin"]

    def slow(ctx: Context) -> Outcome:
        calls.append(ctx.args.key)
        entered.set()
        assert gate.wait(30)
        return original(ctx)

    monkeypatch.setitem(cli.HANDLERS, "pin", slow)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("p")
        await poll_until(entered.is_set, "the handler")
        await pilot.press("p", "x")
        assert status(app) == "an action is already running"
        gate.set()
        await poll_until(lambda: app.actions_done >= 1, "done")
        assert len(calls) == 1, calls
        assert sql("SELECT 1 FROM skips") == []

    drive(make_ctx(tmp_path), run)


def test_an_action_on_a_ticket_that_became_hidden_says_no_longer_listed(tmp_path: Path) -> None:
    seed_ok("AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        app.ctx = hiding(tmp_path)  # the config now hides AB; the list still shows the old row
        await acted(app, pilot, "p")
        assert status(app) == "main:AB-1 is no longer listed"
        await wait_until(app, pilot, lambda: app.state.rows == [], "the row left the list")

    drive(make_ctx(tmp_path), run)
    assert pin_rows() == []


def test_the_pane_closes_with_the_note_when_its_ticket_became_hidden(tmp_path: Path) -> None:
    seed_ok("AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: has_pane(app) and app.detail.data is not None, "pane")  # type: ignore[union-attr]
        app.ctx = hiding(tmp_path)
        await acted(app, pilot, "x")
        await wait_until(app, pilot, lambda: not has_pane(app), "the pane closed")
        assert status(app) == "main:AB-1 is no longer listed"

    drive(make_ctx(tmp_path), run)
    assert sql("SELECT 1 FROM skips") == []


def test_a_gone_answer_for_another_ticket_keeps_the_pane_open(tmp_path: Path) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("enter")
        await wait_until(app, pilot, lambda: has_pane(app) and app.detail.data is not None, "pane")  # type: ignore[union-attr]
        assert app.detail is not None
        other = "main:AB-2" if app.detail.ref == "main:AB-1" else "main:AB-1"
        before = app.actions_done
        gone = actions.Result(f"{other} is no longer listed", ok=False, gone=True, target=other)
        app._start(lambda: (gone, None))
        await wait_until(app, pilot, lambda: app.actions_done > before, "the answer")
        assert has_pane(app)

    drive(make_ctx(tmp_path), run)


def test_actions_from_the_pane_act_on_the_panes_ticket(tmp_path: Path) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("down", "enter")
        await wait_until(app, pilot, lambda: has_pane(app) and app.detail.data is not None, "pane")  # type: ignore[union-attr]
        await acted(app, pilot, "p")
        assert status(app) == "pinned main:AB-2 at position 1"
        assert has_pane(app)

    drive(make_ctx(tmp_path), run)


def test_an_action_key_with_the_header_cursor_on_is_refused(tmp_path: Path) -> None:
    seed_ok("AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("H", "p")
        await idle(app, pilot)
        assert "header cursor" in status(app) and pin_rows() == []

    drive(make_ctx(tmp_path), run)


def test_the_action_keys_on_an_empty_list_do_nothing(tmp_path: Path) -> None:
    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("p", "K", "J", "x", "c", "u", "U", "o", "S")
        await idle(app, pilot)
        assert app.actions_done == 0 and app._started is None

    drive(make_ctx(tmp_path), run)


def test_hostile_titles_never_reach_the_notes(tmp_path: Path, fakebin: FakeBins) -> None:
    for i, title in enumerate(HOSTILE_TITLES, 1):
        seed_ok(f"AB-{i}", title=title[:4000])
    live(fakebin, *[good(f"AB-{i}", title=t[:4000]) for i, t in enumerate(HOSTILE_TITLES, 1)])

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        notes = []
        for _ in range(3):
            await acted(app, pilot, "c")
            notes.append(status(app))
            await pilot.press("down")
        for note in notes:
            assert note.startswith("claimed main:AB-") and "\x1b" not in note and "‮" not in note

    drive(make_ctx(tmp_path), run)


# -- o -----------------------------------------------------------------------------------------


@pytest.fixture
def fake_opener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeOpener:
    fake = FakeOpener(tmp_path / "opener")
    monkeypatch.setenv("PATH", FakeOpener.put_first_on_path(fake.dir, os.environ["PATH"]))
    monkeypatch.setattr(opener, "program_name", lambda: "xdg-open")
    return fake


def test_o_opens_the_url_and_the_app_stays(tmp_path: Path, fake_opener: FakeOpener) -> None:
    seed_ok("AB-1", url="https://tickets.example.test/browse/AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await acted(app, pilot, "o")
        assert status(app) == "opened main:AB-1"
        await wait_until(app, pilot, fake_opener.ran, "the opener")  # type: ignore[arg-type]
        assert app.result() == {
            "intent": "open",
            "selected": [{"key": "AB-1", "site": "main", "board": "zeta"}],
        }
        assert not app._cancel.is_set()

    drive(make_ctx(tmp_path), run)
    assert fake_opener.recorded().argv == ["https://tickets.example.test/browse/AB-1"]


@pytest.mark.parametrize(
    "url",
    ["http://tickets.example.test/browse/AB-1", "https://evil.test/x/AB-2", "-oFoo=AB-1"],
)
def test_o_refuses_a_stored_url_outside_the_pattern(
    tmp_path: Path, fake_opener: FakeOpener, url: str
) -> None:
    seed_ok("AB-1")
    sql("UPDATE tickets SET ticket_json = json_set(ticket_json, '$.url', ?)", url)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await acted(app, pilot, "o")
        assert not fake_opener.ran()
        assert "URL" in status(app) and url not in status(app)
        assert app.result()["intent"] == "back"

    drive(make_ctx(tmp_path), run)


def test_o_with_no_opener_installed_is_a_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    monkeypatch.setattr(opener, "program_name", lambda: "xdg-open")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await acted(app, pilot, "o")
        assert "no opener found" in status(app)

    drive(make_ctx(tmp_path), run)


# -- S ------------------------------------------------------------------------------------------


def test_s_exits_zero_with_the_start_result(tmp_path: Path) -> None:
    seed_ok("AB-1")
    result: dict[str, Any] = {}

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("S")
        await wait_until(app, pilot, lambda: app._started is not None, "the selection")
        result.update(app.result())

    drive(make_ctx(tmp_path), run, has_result_file=True)
    assert result == {
        "intent": "start",
        "selected": [{"key": "AB-1", "site": "main", "board": "zeta"}],
    }


def test_s_releases_the_tuis_own_claim_when_it_selects(tmp_path: Path) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    add_claim("AB-1", holder=f"browse:{ctx.cfg.me_name}")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await pilot.press("S")
        await wait_until(app, pilot, lambda: app._started is not None, "the selection")

    drive(ctx, run, has_result_file=True)
    assert sql("SELECT 1 FROM claims") == []


def test_s_without_a_result_file_refuses_before_it_releases_anything(tmp_path: Path) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    add_claim("AB-1", holder=f"browse:{ctx.cfg.me_name}")
    before = dump()

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await acted(app, pilot, "S")
        assert status(app) == "S needs --result-file"
        assert app._started is None and not app._cancel.is_set()

    drive(ctx, run)
    assert dump() == before


def test_s_on_a_ticket_failing_a_hard_rule_shows_an_error_and_stays(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")
    before = dump()

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await acted(app, pilot, "S")
        assert status(app) == "main:AB-1 cannot be started: it is claimed"
        assert app._started is None and not app._cancel.is_set()

    drive(make_ctx(tmp_path), run, has_result_file=True)
    assert dump() == before


def test_s_on_a_skipped_ticket_is_refused(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_skip("AB-1")

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("a")
        await wait_until(app, pilot, lambda: bool(app.state.rows), "rows")
        await acted(app, pilot, "S")
        assert "cannot be started: it is skipped" in status(app)

    drive(make_ctx(tmp_path), run, has_result_file=True)


# -- ctrl+r ------------------------------------------------------------------------------------


def test_ctrl_r_runs_the_rerank_command_and_a_second_press_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    gate, entered = threading.Event(), threading.Event()
    seen: list[str] = []

    def slow(ctx: Context) -> Outcome:
        seen.append(ctx.command)
        entered.set()
        assert gate.wait(30)
        return Outcome(data={"results": [{"board": "zeta", "outcome": "ok"}], "errors": []})

    monkeypatch.setitem(cli.HANDLERS, "rerank", slow)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("ctrl+r")
        await poll_until(entered.is_set, "the handler")
        assert status(app) == "re-ranking..."
        await pilot.press("ctrl+r")
        assert status(app) == "a re-rank is already running"
        gate.set()
        await poll_until(lambda: app.reranks == 1, "the answer")
        assert status(app) == "re-ranked 1 board" and seen == ["rerank"]

    drive(make_ctx(tmp_path), run)


def test_a_quit_during_a_rerank_cancels_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    entered = threading.Event()
    bound: list[threading.Event | None] = []

    def waits(ctx: Context) -> Outcome:
        bound.append(gateway._cancel_event())
        entered.set()
        event = gateway._cancel_event()
        assert event is not None and event.wait(30)
        raise gateway.Cancelled

    monkeypatch.setitem(cli.HANDLERS, "rerank", waits)

    async def run(app: BrowseApp, pilot: Pilot[Any]) -> None:
        await pilot.press("ctrl+r")
        await poll_until(entered.is_set, "the handler")
        await pilot.press("q")
        await pilot.pause()

    drive(make_ctx(tmp_path), run)
    assert bound[0] is not None and bound[0].is_set()
