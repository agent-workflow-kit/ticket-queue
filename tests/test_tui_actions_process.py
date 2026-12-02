"""Actions and the result file in a real ``browse`` process on a pty (issue #41).

Signals are sent only after the child shows it is inside the action (the fake ticketctl reports
ready); the pids of the fakes are recorded and checked gone; nothing is killed by pattern.
"""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from tests.claimhelpers import good, live
from tests.fakes import FakeBins
from tests.manualhelpers import CONFIG, config_file, events
from tests.openerhelpers import FakeOpener
from tests.procguard import wait_gone
from tests.readhelpers import seed_ok, sql
from tests.test_tui_process import Session


def start(tmp_path: Path, *extra: str, path: str | None = None) -> Session:
    cfg = config_file(tmp_path, CONFIG)
    return Session(
        ["--config", str(cfg), "browse", *extra],
        Path(os.environ["HOME"]),
        env_extra={"PATH": path or os.environ["PATH"]},
    )


def test_q_writes_the_back_result_and_exits_0(tmp_path: Path) -> None:
    seed_ok("AB-1", title="First on the pty")
    out = tmp_path / "result.json"
    s = start(tmp_path, "--result-file", str(out))
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"q")
        assert s.finish() == 0
        s.assert_terminal_restored()
    finally:
        s.close()
    assert json.loads(out.read_text()) == {"intent": "back", "selected": []}
    assert out.stat().st_mode & 0o777 == 0o600


def test_s_writes_the_start_result_and_exits_0(tmp_path: Path) -> None:
    seed_ok("AB-1", title="First on the pty")
    out = tmp_path / "result.json"
    s = start(tmp_path, "--result-file", str(out))
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"S")
        assert s.finish() == 0
        s.assert_terminal_restored()
    finally:
        s.close()
    assert json.loads(out.read_text()) == {
        "intent": "start",
        "selected": [{"key": "AB-1", "site": "main", "board": "zeta"}],
    }


@pytest.mark.parametrize(("sig", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_leaves_no_result_file(tmp_path: Path, sig: signal.Signals, code: int) -> None:
    seed_ok("AB-1", title="First on the pty")
    out = tmp_path / "result.json"
    s = start(tmp_path, "--result-file", str(out))
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"?")
        s.read_until(b"move one page down")
        os.kill(s.proc.pid, sig)
        assert s.finish() == code
        s.assert_terminal_restored()
    finally:
        s.close()
    assert not out.exists() and [p.name for p in tmp_path.iterdir() if "result" in p.name] == []


def test_o_runs_the_opener_detached_and_quit_writes_open(tmp_path: Path) -> None:
    seed_ok("AB-1", title="First on the pty", url="https://tickets.example.test/browse/AB-1")
    fake = FakeOpener(tmp_path / "opener", "xdg-open")
    for other in ("wslview", "open"):  # whichever the platform picks records into the same place
        FakeOpener(tmp_path / "opener", other)
    out = tmp_path / "result.json"
    path = FakeOpener.put_first_on_path(fake.dir, os.environ["PATH"])
    s = Session(
        ["--config", str(config_file(tmp_path, CONFIG)), "browse", "--result-file", str(out)],
        Path(os.environ["HOME"]),
        env_extra={"PATH": path, "DISPLAY": ":9", "CANARY_SECRET_NOTE": "x"},
    )
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"o")
        s.read_until(b"opened main:AB-1")
        os.write(s.master, b"q")
        assert s.finish() == 0
        s.assert_terminal_restored()
    finally:
        s.close()
    assert json.loads(out.read_text())["intent"] == "open"
    assert fake.ran()
    seen = fake.recorded()
    assert seen.argv == ["https://tickets.example.test/browse/AB-1"]
    assert seen.stdin == seen.stdout == seen.stderr == "/dev/null"
    assert "CANARY_SECRET_NOTE" not in seen.env


@pytest.mark.parametrize(("sig", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_during_a_claim_writes_no_claim_and_no_file(
    tmp_path: Path, fakebin: FakeBins, sig: signal.Signals, code: int
) -> None:
    seed_ok("AB-1", title="First on the pty")
    live(fakebin, good("AB-1"), responses=[{"match": ["get"], "sleep": 120}])
    out = tmp_path / "result.json"
    s = start(tmp_path, "--result-file", str(out))
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"c")
        pids = fakebin.wait_ready("ticketctl", count=1)  # the live read is running
        os.kill(s.proc.pid, sig)
        assert s.finish() == code
        s.assert_terminal_restored()
        assert b"Traceback" not in s.out
    finally:
        s.close()
    assert sql("SELECT COUNT(*) FROM claims") == [(0,)]
    assert events("claim") == []
    assert sql("SELECT COUNT(*) FROM leases") == [(0,)]
    assert not out.exists()
    assert all(wait_gone(pid) for pid in pids)
