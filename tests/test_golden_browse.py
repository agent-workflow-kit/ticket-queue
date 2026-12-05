"""Golden files for the ``browse --result-file`` document, one per intent (issue #44).

The documents are produced by the real TUI code path (``tui_app.run`` driven headless by the
pilot, no terminal), so the bytes are what a caller would read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.golden import assert_golden
from tests.helpers import validate_against
from tests.readhelpers import seed_ok
from tests.test_tui_result_run import run_with
from tests.tuihelpers import make_ctx
from tests.tuipilot import poll_until
from ticket_queue.tui import app as tui_app


def check(path: Path, name: str) -> None:
    text = path.read_text(encoding="utf-8")
    validate_against("cli/browse-result.json", json.loads(text))
    assert_golden(name, text)


def test_browse_result_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await pilot.press("S")
        await poll_until(lambda: app._cancel.is_set(), "the exit")

    run_with(monkeypatch, make_ctx(tmp_path), out, script)
    check(out, "browse-result-start.json")


def test_browse_result_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        app._opened = {"key": "AB-1", "site": "main", "board": "zeta"}  # as ``o`` records it
        await pilot.press("q")

    run_with(monkeypatch, make_ctx(tmp_path), out, script)
    check(out, "browse-result-open.json")


def test_browse_result_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_ok("AB-1")
    out = tmp_path / "out.json"

    async def script(app: tui_app.BrowseApp, pilot: Any) -> None:
        await pilot.press("q")

    run_with(monkeypatch, make_ctx(tmp_path), out, script)
    check(out, "browse-result-back.json")
