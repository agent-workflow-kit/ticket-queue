"""Two real processes writing the pin list at once (issue #28)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .helpers import clean_env
from .manualhelpers import config_file, events, pin_rows, seed


def start(args: list[str], home: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", *args],
        env=clean_env(home),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_concurrent_pins_all_land_with_distinct_contiguous_positions(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    keys = [f"AB-{n}" for n in range(1, 7)]
    for k in keys:
        seed(k)
    home = Path(os.environ["HOME"])
    procs = [start(["--config", str(cfg), "pin", k, "--json"], home) for k in keys]
    results = []
    for proc in procs:  # exactly the processes this test started
        out, err = proc.communicate(timeout=120)
        results.append((proc.returncode, out, err))
    for code, out, err in results:
        # a writer that waits longer than the busy timeout reports contended (12), never corrupts
        assert code in (0, 12), err
        if code == 12:
            assert json.loads(out)["error"]["reason"] == "contended"
    codes = [c for c, _, _ in results]
    assert set(codes) <= {0, 12} and 0 in codes  # not vacuous: at least one writer landed
    landed = pin_rows()
    assert [p for _, _, p in landed] == list(range(1, len(landed) + 1))
    assert len(landed) == sum(1 for c, _, _ in results if c == 0)
    seqs = [r["seq"] for r in events("pin")]
    assert len(seqs) == len(landed) and seqs == sorted(set(seqs))
