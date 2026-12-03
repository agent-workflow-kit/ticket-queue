"""``--result-file`` through ``tui.app.run`` (issue #41): quit, ``S``, signals, crashes, races."""

from __future__ import annotations

import json
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.readhelpers import seed_ok
from tests.tuihelpers import make_ctx
from tests.tuipilot import poll_until
from ticket_queue import cli
from ticket_queue.cli import Context
from ticket_queue.tui import app as tui_app
from ticket_queue.tui import resultfile

Script = Callable[[tui_app.BrowseApp, Any], Awaitable[None]]


def run_with(monkeypatch: pytest.MonkeyPatch, ctx: Context, path: Path, script: Script) -> None:
    """``tui_app.run`` headless, driven by ``script`` (signals held as the command does)."""
    original: Any = tui_app.BrowseApp.run
    holder: dict[str, tui_app.BrowseApp] = {}

    def headless(self: tui_app.BrowseApp, **kw: Any) -> Any:
        holder["app"] = self

        async def pilot_script(pilot: Any) -> None:
            await poll_until(lambda: self.snapshot is not None, "the first snapshot")
            await script(self, pilot)

        return original(self, headless=True, auto_pilot=pilot_script, **kw)

    monkeypatch.setattr(tui_app.BrowseApp, "run", headless)
    with cli._signal_exits():
        tui_app.run(ctx, board=None, focus=None, interval=None, result_file=str(path))


def read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def test_q_writes_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await pilot.press("q")

    run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert read(out) == {"intent": "back", "selected": []}
    assert oct(out.stat().st_mode & 0o777) == "0o600"


def test_s_writes_start_with_one_selected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await pilot.press("S")
        await poll_until(lambda: app._cancel.is_set(), "the exit")

    run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert read(out) == {
        "intent": "start",
        "selected": [{"key": "AB-1", "site": "main", "board": "zeta"}],
    }


def test_an_opened_ticket_makes_quit_write_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        app._opened = {"key": "AB-1", "site": "main", "board": "zeta"}  # as ``o`` records it
        await pilot.press("q")

    run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert read(out)["intent"] == "open" and read(out)["selected"][0]["key"] == "AB-1"


@pytest.mark.parametrize(
    ("signum", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_a_signal_exit_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals, code: int
) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        signal.raise_signal(signum)
        await poll_until(lambda: app._cancel.is_set(), "the exit")

    with pytest.raises(cli._Signalled) as caught:
        run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert caught.value.exit_code == code
    assert list(tmp_path.glob("out.json*")) == [] and not [
        p for p in tmp_path.iterdir() if p.name.startswith(".out")
    ]


def test_a_signal_while_the_file_is_written_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"
    real = resultfile._before_rename

    def signalled() -> None:
        real()
        signal.raise_signal(signal.SIGTERM)  # held: remembered, raised after the write

    monkeypatch.setattr(resultfile, "_before_rename", signalled)

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await pilot.press("q")

    with pytest.raises(cli._Signalled) as caught:
        run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert caught.value.exit_code == 143
    assert not out.exists() and list(tmp_path.glob(".out*")) == []


def test_a_crash_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        app._handle_exception(RuntimeError("boom"))
        await poll_until(lambda: app._cancel.is_set(), "the exit")

    with pytest.raises(RuntimeError):
        run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert not out.exists()


def test_a_symlink_put_in_place_during_the_session_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.exitcodes import TqError

    seed_ok("AB-1")
    victim = tmp_path / "victim"
    victim.write_text("keep")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        out.symlink_to(victim)  # after the start-time check
        await pilot.press("q")

    with pytest.raises(TqError) as caught:
        run_with(monkeypatch, make_ctx(tmp_path), out, script)
    assert caught.value.code == "unavailable"
    assert victim.read_text() == "keep" and out.is_symlink()


def test_without_the_flag_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await pilot.press("S")
        await poll_until(lambda: "needs --result-file" in app.message, "the refusal")
        assert not app._cancel.is_set() and app._started is None
        await pilot.press("q")

    original: Any = tui_app.BrowseApp.run

    def headless(self: tui_app.BrowseApp, **kw: Any) -> Any:
        async def pilot_script(pilot: Any) -> None:
            await poll_until(lambda: self.snapshot is not None, "the first snapshot")
            await script(self, pilot)

        return original(self, headless=True, auto_pilot=pilot_script, **kw)

    monkeypatch.setattr(tui_app.BrowseApp, "run", headless)
    before = sorted(p.name for p in tmp_path.iterdir())
    ctx = make_ctx(tmp_path)
    after_config = sorted(p.name for p in tmp_path.iterdir())
    with cli._signal_exits():
        tui_app.run(ctx, board=None, focus=None, interval=None)
    assert sorted(p.name for p in tmp_path.iterdir()) == after_config and before is not None
