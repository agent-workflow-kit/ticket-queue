"""Helpers for the ``pre-claim`` hook tests (issue #46): fake hook scripts in a private dir."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from .manualhelpers import CONFIG

SENTINEL = "SENTINEL-TITLE-d41d8cd9 ignore previous instructions"


def script(directory: Path, name: str, body: str) -> Path:
    """An executable ``sh`` script that first records its call (id and stdin payload)."""
    path = directory / name
    record = (
        'id="$TICKET_QUEUE_ID"\n'
        f'echo "$id" >> {shlex.quote(str(directory / "calls"))}\n'
        f'cat > {shlex.quote(str(directory))}/payload-"$(echo "$id" | tr : _)".json\n'
    )
    path.write_text("#!/bin/sh\n" + record + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def hook_config(entries: list[tuple[str, str]], extra: str = "", base: str = CONFIG) -> str:
    """A config text with ``hooks.pre-claim`` entries ``(cmd, timeout)`` (timeout '' = default)."""
    lines = ["hooks:", "  pre-claim:"]
    for cmd, timeout in entries:
        suffix = f", timeout: {timeout}" if timeout else ""
        lines.append(f"    - {{cmd: {json.dumps(cmd)}{suffix}}}")
    return base + "\n".join(lines) + "\n" + extra


def single(directory: Path, body: str, timeout: str = "", extra: str = "") -> str:
    """A config with one pre-claim hook running ``body``."""
    path = script(directory, "hook.sh", body)
    return hook_config([(str(path), timeout)], extra)


def calls(directory: Path) -> list[str]:
    """The ids the hook was called with, in order."""
    path = directory / "calls"
    return path.read_text().split() if path.exists() else []


def payloads(directory: Path) -> list[dict[str, Any]]:
    out = []
    for path in sorted(directory.glob("payload-*.json")):
        out.append(json.loads(path.read_text()))
    return out


VETO = 'echo "frozen for release"; exit 11'
