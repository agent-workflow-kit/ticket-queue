"""Helpers for the TUI tests (issue #39): a context, a seeded store and a hostile corpus."""

from __future__ import annotations

from pathlib import Path

from tests.manualhelpers import CONFIG, config_file
from ticket_queue.cli import Context, _context

HOSTILE_TITLES = [
    "\x1b[2J\x1b]0;owned\x07 title",
    "evil‮txt.exe",
    "zero‍width⁦iso⁩",
    "nul\x00byte\x7f",
    "line\nbreak\r\ttab",
    "z" + "́" * 60,
    "中文" * 40,
    "\ud800 lone surrogate".encode("utf-8", "surrogatepass").decode("utf-8", "replace"),
    "<untrusted>[bold red]markup[/] {x}</untrusted>",
    "x" * 5000,
]


def make_ctx(tmp_path: Path, *argv: str, config: str = CONFIG) -> Context:
    """The context ``ticket-queue browse`` would run with (isolated HOME from conftest)."""
    path = config_file(tmp_path, config)
    return _context(["--config", str(path), "browse", *argv])
