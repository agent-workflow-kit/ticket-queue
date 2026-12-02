"""``R`` in a real ``browse`` process on a pty (issue #40): quit and signals mid-refresh.

The fake ticketctl sleeps in ``search``; the test sends the signal only after the fake reports it
started. The lease must be gone afterwards, nothing committed, the terminal restored, and the
child fakes gone (by recorded pid).
"""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from tests.fakes import FakeBins
from tests.manualhelpers import config_file
from tests.procguard import wait_gone
from tests.refreshhelpers import CONFIG as RCONFIG
from tests.refreshhelpers import rows, seed_pool
from tests.test_tui_process import Session


def start(tmp_path: Path) -> Session:
    cfg = config_file(tmp_path, RCONFIG)
    return Session(
        ["--config", str(cfg), "browse"],
        Path(os.environ["HOME"]),
        env_extra={"PATH": os.environ["PATH"]},
    )


@pytest.mark.parametrize(("sig", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_during_a_refresh_releases_the_lease_and_commits_nothing(
    tmp_path: Path, fakebin: FakeBins, sig: signal.Signals, code: int
) -> None:
    seed_pool(fakebin, responses=[{"match": ["search"], "sleep": 120}])
    s = start(tmp_path)
    try:
        s.read_until(b"no tickets")
        os.write(s.master, b"R")  # the refresh starting proves the loop finished its start
        pids = fakebin.wait_ready("ticketctl", count=2)  # whoami, then the sleeping search
        assert rows("SELECT object FROM leases") == [("refresh:main",)]
        os.kill(s.proc.pid, sig)  # the pid this test started
        assert s.finish() == code
        s.assert_terminal_restored()
        assert b"Traceback" not in s.out
    finally:
        s.close()
    assert rows("SELECT COUNT(*) FROM leases") == [(0,)]
    assert rows("SELECT COUNT(*) FROM boards") == [(0,)]  # no failure recorded, nothing committed
    assert rows("SELECT COUNT(*) FROM tickets") == [(0,)]
    assert all(wait_gone(pid) for pid in pids)


def test_q_during_a_refresh_exits_0_and_releases_the_lease(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_pool(fakebin, responses=[{"match": ["search"], "sleep": 120}])
    s = start(tmp_path)
    try:
        s.read_until(b"no tickets")
        os.write(s.master, b"R")
        pids = fakebin.wait_ready("ticketctl", count=2)
        os.write(s.master, b"q")
        assert s.finish() == 0
        s.assert_terminal_restored()
    finally:
        s.close()
    assert rows("SELECT COUNT(*) FROM leases") == [(0,)]
    assert rows("SELECT COUNT(*) FROM boards") == [(0,)]
    assert all(wait_gone(pid) for pid in pids)
