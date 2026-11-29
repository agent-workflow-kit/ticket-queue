"""Helpers for the handler tests of ``boards`` and ``validate``: a config on disk and a CLI run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ticket_queue.cli import main

TWO_BOARDS = """\
ticketctl:
  default_site: main
boards:
  zeta:
    source: {query: mine}
  alpha:
    enabled: false
    site: other
    source: {projects: [ABC]}
  mid:
    source: {labels: [x]}
"""


def write_config(directory: Path, text: str, name: str = "config.yaml") -> Path:
    """A private config file (mode 0600) in ``directory``."""
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def run(
    capsys: pytest.CaptureFixture[str], config: Path | None, *argv: str
) -> tuple[int, str, str]:
    flags = ["--config", str(config)] if config is not None else []
    code = main([*flags, *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def run_json(
    capsys: pytest.CaptureFixture[str], config: Path | None, *argv: str
) -> tuple[int, dict[str, Any]]:
    code, out, _ = run(capsys, config, *argv, "--json")
    return code, json.loads(out)
