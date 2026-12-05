"""Golden-file helper: compare text against a checked-in file under ``tests/golden/``.

Set ``TQ_UPDATE_GOLDEN=1`` to (re)write the file instead of comparing.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

GOLDEN_DIR = Path(__file__).parent / "golden"
UPDATE_ENV = "TQ_UPDATE_GOLDEN"


def assert_golden(name: str, actual: str, *, directory: Path = GOLDEN_DIR) -> None:
    """Assert that ``actual`` equals the golden file ``directory/name``."""
    path = (directory / name).resolve()
    if directory.resolve() not in path.parents:
        raise ValueError(f"golden name escapes the golden directory: {name!r}")
    if os.environ.get(UPDATE_ENV) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(actual.encode("utf-8"))
        return
    if not path.is_file():
        raise AssertionError(f"missing golden file {path}; run with {UPDATE_ENV}=1 to create it")
    expected = path.read_bytes().decode("utf-8")
    assert actual == expected, f"output differs from golden file {path}"


def stable(text: str) -> str:
    """Replace the values that differ between runs: a measured duration, a random run id and the
    input hash (it covers the per-test command path)."""
    text = re.sub(r'"duration_ms": \d+', '"duration_ms": 0', text)
    text = re.sub(r'"run_id": "[0-9a-f]{32}"', '"run_id": "' + "0" * 32 + '"', text)
    return re.sub(r'"input_hash": "[0-9a-f]{64}"', '"input_hash": "' + "0" * 64 + '"', text)
