"""``browse`` as a command (issue #39): the extra, the options and the terminal checks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.cmdhelpers import run
from tests.helpers import clean_env, validate_against
from tests.manualhelpers import CONFIG, config_file
from tests.test_scaffold import _TEXTUAL_GUARD
from ticket_queue import cli, cmd_browse


def run_without_textual(argv: list[str], home: Path) -> subprocess.CompletedProcess[str]:
    """The real command line with every import of ``textual`` refused (the extra is missing)."""
    code = (
        _TEXTUAL_GUARD
        + "from ticket_queue.cli import main\n"
        + f"raise SystemExit(main({argv!r}))\n"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=clean_env(home),
        start_new_session=True,
        timeout=60,
        check=False,
    )


def test_without_the_extra_the_command_exits_12_tui_missing(tmp_path: Path) -> None:
    proc = run_without_textual(["browse", "--json"], tmp_path)
    assert proc.returncode == 12
    body = json.loads(proc.stdout)
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == "tui_missing"
    assert "ticket-queue[tui]" in body["error"]["message"]
    assert proc.stderr.startswith("ticket-queue: error:")


def test_without_the_extra_the_message_names_the_install_command(tmp_path: Path) -> None:
    proc = run_without_textual(["browse"], tmp_path)
    assert proc.returncode == 12 and cmd_browse.INSTALL in proc.stderr


def test_the_missing_extra_wins_over_every_other_check(tmp_path: Path) -> None:
    proc = run_without_textual(["browse", "--board", "nope", "--interval", "1s"], tmp_path)
    assert proc.returncode == 12


def test_a_missing_import_inside_the_app_is_tui_missing_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "ticket_queue.tui.app", None)  # an import raises ImportError
    code, out, _ = run(capsys, config_file(tmp_path), "browse", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "tui_missing"


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """A terminal is there and the app does not really run: its arguments are recorded."""
    seen: list[dict[str, object]] = []
    monkeypatch.setattr(cmd_browse, "_require_terminal", lambda: None)

    from ticket_queue.tui import app

    def fake_run(ctx: object, **kwargs: object) -> None:
        seen.append(kwargs)

    monkeypatch.setattr(app, "run", fake_run)
    return seen


def test_the_options_reach_the_app(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    code, _, _ = run(
        capsys, cfg, "browse", "--board", "mid", "--focus", "ab-2", "--interval", "30s"
    )
    assert code == 0
    assert terminal == [{"board": "mid", "focus": "AB-2", "interval": 30.0}]


def test_the_configured_interval_applies_and_zero_turns_it_off(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, config_file(tmp_path, CONFIG + "browse:\n  refresh_interval: 3m\n"), "browse")
    run(capsys, config_file(tmp_path), "browse")
    run(capsys, config_file(tmp_path), "browse", "--interval", "0s")
    assert [t["interval"] for t in terminal] == [180.0, 120.0, None]


@pytest.mark.parametrize("argv", [["--interval", "1s"], ["--interval", "2d"], ["--interval", "x"]])
def test_an_interval_out_of_bounds_exits_2(
    terminal: list[dict[str, object]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    code, _, err = run(capsys, config_file(tmp_path), "browse", *argv)
    assert code == 2 and "--interval" in err and terminal == []


def test_a_configured_interval_out_of_bounds_exits_2_naming_the_key(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path, CONFIG + "browse:\n  refresh_interval: 1s\n")
    code, _, err = run(capsys, cfg, "browse")
    assert code == 2 and "browse.refresh_interval" in err and terminal == []
    # other commands are not failed by it
    assert run(capsys, cfg, "list")[0] == 0


def test_an_unknown_or_excluded_board_exits_10(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    assert run(capsys, cfg, "browse", "--board", "nope")[0] == 10
    code, _, err = run(capsys, cfg, "browse", "--board", "alpha")
    assert code == 10 and "excluded" in err and terminal == []


def test_without_a_terminal_it_exits_2_and_starts_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.tui import app

    monkeypatch.setattr(app, "run", lambda *a, **k: pytest.fail("the app must not start"))
    code, _, err = run(capsys, config_file(tmp_path), "browse")
    assert code == 2 and "needs a terminal" in err


def test_the_command_reads_the_store_without_creating_it(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_queue import statedir

    run(capsys, config_file(tmp_path), "browse")
    assert not statedir.state_directory().exists()


def test_browse_is_registered_by_name() -> None:
    assert cli.HANDLERS["browse"].__name__ == "handler"
