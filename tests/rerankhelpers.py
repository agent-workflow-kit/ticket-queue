"""Helpers for the re-rank run tests (issue #34): a config with a custom command, seeded pools."""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import cmd_refresh, cmd_rerank

from .cmdhelpers import run_json, write_config
from .helpers import ROOT
from .readhelpers import OLD, seed_ok

HIGH = {"name": "High", "rank": 2}
MEDIUM = {"name": "Medium", "rank": 3}
LOW = {"name": "Low", "rank": 4}

# Prints the candidate keys back in reverse order: a valid output document.
REVERSE = """
    import json, sys
    doc = json.load(sys.stdin)
    keys = [c["key"] for c in doc["candidates"]]
    keys.reverse()
    print(json.dumps({"schema_version": 1, "run_id": doc["run_id"],
                      "ranking": [{"key": k, "reason": "because " + k} for k in keys]}))
"""

# Echoes the input order: a valid output that changes nothing.
SAME = REVERSE.replace("keys.reverse()", "pass")


def script(tmp_path: Path, body: str, name: str = "cmd.py") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return path


def config(tmp_path: Path, body: str | None = REVERSE, *, extra: str = "", **rerank: Any) -> Path:
    """A config whose re-rank command runs ``body`` as a Python script (None: no command)."""
    fields: dict[str, Any] = {"enabled": True, "timeout": "20s"}
    if body is not None:
        path = script(tmp_path, body)
        fields["command"] = [sys.executable, "-I", str(path)]
    fields.update(rerank)
    text = (
        "ticketctl:\n  default_site: main\n"
        f"rerank: {json.dumps(fields)}\n"
        "boards:\n"
        "  zeta:\n    source: {projects: [AB]}\n    goals: ship the thing\n"
        "  mid:\n    source: {labels: [x]}\n    rerank: {enabled: false}\n"
        + extra
    )  # fmt: skip
    return write_config(tmp_path, text)


def plugin_copy(tmp_path: Path) -> Path:
    """A private (owner-only) copy of the bundled plugin directory, usable as ``plugin_dir``."""
    target = tmp_path / "myplugin"
    shutil.copytree(ROOT / "plugin", target)
    for p in [target, *target.rglob("*")]:
        p.chmod(0o700 if p.is_dir() else 0o600)
    return target


def seed_three() -> None:
    """AB-1 > AB-2 > AB-3 by deterministic score (all in board zeta, all eligible)."""
    seed_ok("AB-1", priority=HIGH)
    seed_ok("AB-2", priority=MEDIUM)
    seed_ok("AB-3", priority=LOW)


def order(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> list[str]:
    """The keys ``list`` prints, in order."""
    code, body = run_json(capsys, cfg, "list", *argv)
    assert code == 0, body
    return [t["key"] for t in body["tickets"]]


def tickets(capsys: pytest.CaptureFixture[str], cfg: Path) -> dict[str, dict[str, Any]]:
    code, body = run_json(capsys, cfg, "list", "--all")
    assert code == 0
    return {t["key"]: t for t in body["tickets"]}


class Clock:
    """The re-rank clock of both commands, movable by a test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: datetime) -> None:
        self.at = start
        monkeypatch.setattr(cmd_rerank, "_now", lambda: self.at)
        monkeypatch.setattr(cmd_refresh, "_now", lambda: self.at)

    def advance(self, **kw: float) -> None:
        self.at += timedelta(**kw)


__all__ = [
    "OLD",
    "REVERSE",
    "SAME",
    "Clock",
    "config",
    "order",
    "plugin_copy",
    "script",
    "seed_three",
    "tickets",
]
