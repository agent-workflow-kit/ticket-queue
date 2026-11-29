"""The handlers of #10 import first without a cycle with ``cli``."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["cmd_boards", "cmd_validate", "plugin_check", "profile_check"])
def test_module_imports_first_without_a_cycle(module: str) -> None:
    # A fresh interpreter, so that an earlier import of ``cli`` cannot hide a cycle.
    done = subprocess.run(
        [sys.executable, "-I", "-c", f"import ticket_queue.{module}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
