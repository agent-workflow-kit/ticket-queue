"""Helpers for the bundled re-rank tests (issue #36): the fake claude-session scenarios and probes.

Everything runs against ``tests/fakebin/claude-session`` in an isolated HOME and state directory;
nothing touches a real claude-session, the real crontab or ``~/.local/state/ticket-queue``.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import plugin_check, statedir

from .cmdhelpers import run_json
from .fakes import FakeBins
from .rerankhelpers import config, seed_three


def bundled_marker() -> str:
    return plugin_check.read_marker(plugin_check.bundled_plugin_dir(), plugin_check.DEFAULT_SKILL)


def agent(**over: Any) -> dict[str, Any]:
    """The modelled skill: writes a reversed ranking and echoes the bundled marker."""
    base: dict[str, Any] = {"order": "reverse", "marker": bundled_marker()}
    base.update(over)
    return base


def rig(tmp_path: Path, fakebin: FakeBins, *, extra: str = "", **rerank: Any) -> Path:
    """A bundled-slot config (no ``rerank.command``), three seeded tickets, a working fake."""
    cfg = config(tmp_path, None, extra=extra, **rerank)
    seed_three()
    fakebin.scenario("claude-session", agent=agent())
    return cfg


def rerank(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> tuple[int, dict[str, Any]]:
    return run_json(capsys, cfg, "rerank", *argv)


def zeta(body: dict[str, Any]) -> dict[str, Any]:
    results = body["results"] if "results" in body else body["error"]["details"]["results"]
    (res,) = [r for r in results if r["board"] == "zeta"]
    return res


def calls(fakebin: FakeBins, command: str) -> list[list[str]]:
    """The argv (without the program name) of every call of ``command``, in order."""
    return [a for a in fakebin.argvs("claude-session") if a and a[0] == command]


def fake_sessions(fakebin: FakeBins) -> list[dict[str, Any]]:
    path = fakebin.path / "sessions.json"
    return json.loads(path.read_text()) if path.exists() else []


def tmp_entries() -> list[str]:
    tmp = statedir.state_directory() / "tmp"
    return sorted(p.name for p in tmp.iterdir()) if tmp.exists() else []


def flag(argv: list[str], name: str) -> list[str]:
    """The values of every ``name VALUE`` pair in ``argv``."""
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == name]


def fake_sid(n: int = 1) -> str:
    """The id the fake gives its ``n``-th session (its documented scheme: base32 of the count)."""
    return "cs-" + base64.b32encode(n.to_bytes(5, "big")).decode().lower()


def artifact_dir(fakebin: FakeBins, n: int = 1) -> Path:
    """Where the fake freezes the artifact of its ``n``-th session (without the sequence)."""
    return fakebin.path / "state" / "private" / fake_sid(n) / "runs" / "1" / "artifact"


def plant(path: Path, body: bytes = b"{}") -> dict[str, Any]:
    """Create ``path`` (parents 0700) and return the report ``artifact`` that describes it."""
    import hashlib

    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.write_bytes(body)
    return {
        "name": path.name, "path": str(path), "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
    }  # fmt: skip
