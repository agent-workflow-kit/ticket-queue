"""``browse`` as a command (issue #39): the extra, the options and the terminal checks."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from collections.abc import Iterator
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


_KEPT = ("ticket_queue.tui.options", "ticket_queue.tui.resultfile")  # imported by cmd_browse


@pytest.fixture
def fresh_tui_imports() -> Iterator[None]:
    """Every TUI module is imported afresh in the test, then the original modules come back.

    Earlier tests have imported the modules already; without this a refused ``rich`` or ``textual``
    import would find ``cells`` cached and succeed, and a re-import would leave the package
    attribute ``tui.app`` pointing at a module that ``sys.modules`` no longer holds.
    """
    pkg = sys.modules["ticket_queue.tui"]
    saved = {
        n: m for n, m in sys.modules.items() if n.startswith("ticket_queue.tui.") and n not in _KEPT
    }
    for name in saved:
        del sys.modules[name]
        vars(pkg).pop(name.rsplit(".", 1)[1], None)  # ``from . import cells`` would find it
    try:
        yield
    finally:
        for name in [n for n in sys.modules if n.startswith("ticket_queue.tui.")]:
            if name not in _KEPT:
                del sys.modules[name]
                if name not in saved:  # imported during the test and not restored
                    vars(pkg).pop(name.rsplit(".", 1)[1], None)
        sys.modules.update(saved)
        for name, module in saved.items():
            setattr(pkg, name.rsplit(".", 1)[1], module)


def test_a_missing_textual_import_inside_the_app_is_tui_missing_too(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fresh_tui_imports: None,
) -> None:
    monkeypatch.setitem(sys.modules, "textual.app", None)  # an import raises ImportError
    code, out, _ = run(capsys, config_file(tmp_path), "browse", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "tui_missing"


def test_a_missing_rich_import_is_tui_missing_too(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fresh_tui_imports: None,
) -> None:
    monkeypatch.setitem(sys.modules, "rich.cells", None)
    code, out, _ = run(capsys, config_file(tmp_path), "browse", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "tui_missing"


def test_another_import_error_is_an_internal_error_not_tui_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "ticket_queue.tui.app", None)  # ImportError of our own module
    code, out, err = run(capsys, config_file(tmp_path), "browse", "--json")
    assert code == 1 and "tui_missing" not in out + err


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """A terminal is there and the app does not really run: its arguments are recorded."""
    seen: list[dict[str, object]] = []
    monkeypatch.setattr(cmd_browse, "_require_terminal", lambda: None)

    app = importlib.import_module("ticket_queue.tui.app")  # the module cmd_browse will find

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
    assert terminal == [{"board": "mid", "focus": "AB-2", "interval": 30.0, "result_file": None}]


def test_the_result_file_reaches_the_app_after_its_start_checks(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "result.json"
    out.write_text("")  # an empty file of the user's: removed by the start check, written at exit
    code, _, _ = run(capsys, config_file(tmp_path), "browse", "--result-file", str(out))
    assert code == 0 and terminal[0]["result_file"] == str(out) and not out.exists()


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
    app = importlib.import_module("ticket_queue.tui.app")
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


def test_the_result_file_is_checked_before_the_app_starts(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "result.json"
    target.write_text('{"intent": "back", "selected": []}', encoding="utf-8")
    code, _, _ = run(capsys, config_file(tmp_path), "browse", "--result-file", str(target))
    assert code == 0 and not target.exists() and len(terminal) == 1


def test_a_refused_result_file_exits_2_and_starts_nothing(
    terminal: list[dict[str, object]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "result.json"
    target.write_text("not json", encoding="utf-8")
    code, out, _ = run(
        capsys, config_file(tmp_path), "browse", "--json", "--result-file", str(target)
    )
    error = json.loads(out)["error"]
    assert code == 2 and error["reason"] == "result_file_exists" and terminal == []
    assert target.exists()


def test_no_tui_module_object_outlives_its_sys_modules_entry() -> None:
    """After the ``fresh_tui_imports`` tests: package attributes match sys.modules."""
    pkg = sys.modules["ticket_queue.tui"]
    for attr, value in vars(pkg).items():
        if getattr(value, "__name__", "") == f"ticket_queue.tui.{attr}":
            assert sys.modules.get(value.__name__) is value
