"""Golden files for the pin list and skip commands: pin, unpin, move, skip, unskip (issue #44).

The manual commands read the clock through ``manual._now``; it is pinned to a fixed instant in 2036
so every stamp and expiry in the output is deterministic.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ticket_queue import manual

from .cmdhelpers import run
from .golden import assert_golden
from .helpers import validate_against
from .manualhelpers import config_file, seed

NOW = datetime(2036, 12, 1, 9, 0, 0, tzinfo=UTC)


def golden(
    capsys: pytest.CaptureFixture[str], cfg: Path, name: str, schema: str, *argv: str
) -> None:
    code, out, _ = run(capsys, cfg, *argv, "--json")
    assert code == 0, out
    validate_against(f"cli/{schema}.json", json.loads(out))
    assert_golden(f"{name}.json", out)


def test_pin_list_and_skip_goldens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manual, "_now", lambda: NOW)
    cfg = config_file(tmp_path)
    for key in ("AB-1", "AB-2"):
        seed(key)
    run(capsys, cfg, "pin", "AB-1", "--json")
    golden(capsys, cfg, "pin", "pin", "pin", "AB-2", "--top", "--expires", "2d")
    golden(capsys, cfg, "move", "move", "move", "AB-2", "--to", "2")
    golden(capsys, cfg, "unpin", "unpin", "unpin", "AB-1")
    reason = tmp_path / "reason.txt"
    reason.write_text("waiting for the design review", encoding="utf-8")
    golden(capsys, cfg, "skip", "skip", "skip", "AB-1", "--for", "2d", "--reason-file", str(reason))
    golden(capsys, cfg, "unskip", "unskip", "unskip", "AB-1")
