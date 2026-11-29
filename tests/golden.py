"""Golden-file helper: compare text against a checked-in file under ``tests/golden/``.

Set ``TICKET_QUEUE_UPDATE_GOLDEN=1`` to (re)write the file instead of comparing.
"""

from __future__ import annotations

import os
from pathlib import Path

GOLDEN_DIR = Path(__file__).parent / "golden"
UPDATE_ENV = "TICKET_QUEUE_UPDATE_GOLDEN"


def assert_golden(name: str, actual: str, *, directory: Path = GOLDEN_DIR) -> None:
    """Assert that ``actual`` equals the golden file ``directory/name``."""
    path = (directory / name).resolve()
    if directory.resolve() not in path.parents:
        raise ValueError(f"golden name escapes the golden directory: {name!r}")
    if os.environ.get(UPDATE_ENV) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8", newline="\n")
        return
    if not path.is_file():
        raise AssertionError(f"missing golden file {path}; run with {UPDATE_ENV}=1 to create it")
    expected = path.read_text(encoding="utf-8")
    assert actual == expected, f"output differs from golden file {path}"
