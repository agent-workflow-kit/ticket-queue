"""Real processes running the bundled re-rank (issue #36): signals, concurrency and a crashed run.

The fake claude-session holds its ``exec`` (``exec_hold``) and tells the test, through its ready
file, when it is running, so no test relies on a fixed sleep. Every process started here is waited
for or killed by its own recorded pid in ``finish`` and the tests' own cleanup.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from .bundledhelpers import agent, calls, fake_sessions, rerank, rig, tmp_entries, zeta
from .fakes import FakeBins
from .helpers import clean_env
from .manualhelpers import sql
from .refreshhelpers import log_records, rows


def start(args: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", *args],
        env=clean_env(Path(os.environ["HOME"])),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish(proc: subprocess.Popen[str]) -> tuple[int, str, str]:
    try:
        out, err = proc.communicate(timeout=120)
        return proc.returncode, out, err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def hold(fakebin: FakeBins, seconds: float) -> None:
    fakebin.scenario("claude-session", agent=agent(), exec_hold=seconds)


def test_two_concurrent_bundled_runs_of_one_board_launch_exactly_one_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin)
    hold(fakebin, 3)
    first = start(["--config", str(cfg), "rerank", "--json"])
    try:
        fakebin.wait_ready("claude-session")
        code, body = rerank(capsys, cfg)
        assert code == 0 and zeta(body)["outcome"] == "already_running"
        code1, out, err = finish(first)
    finally:
        finish(first)
    assert code1 == 0, err
    assert zeta(json.loads(out))["outcome"] == "ok"
    assert len(calls(fakebin, "start")) == 1
    assert rows("SELECT started FROM rerank_runs") == [(1,)]
    assert rows("SELECT count(*) FROM rerank_results") == [(1,)]
    assert rows("SELECT count(*) FROM leases") == [(0,)]
    assert tmp_entries() == []


@pytest.mark.parametrize(
    ("sig", "exit_code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_a_signal_mid_run_kills_the_session_group_and_leaves_results_and_leases_consistent(
    sig: signal.Signals, exit_code: int, tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin)
    hold(fakebin, 60)
    proc = start(["--config", str(cfg), "rerank", "--json"])
    try:
        (pid,) = fakebin.wait_ready("claude-session")
        proc.send_signal(sig)
        code, _, _ = finish(proc)
    finally:
        finish(proc)
    assert code == exit_code
    assert gone(pid)  # the exec child died with its group
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]
    assert rows("SELECT count(*) FROM leases") == [(0,)]
    assert rows("SELECT started FROM rerank_runs") == [(1,)]  # the start stays counted
    assert [r for r in log_records() if r["event"] == "rerank"] == []
    assert tmp_entries() == []  # the run directory and the lock are gone
    assert all(s.get("forgotten") for s in fake_sessions(fakebin))


def test_a_killed_run_leaves_a_lock_and_directory_that_the_next_run_sweeps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin)
    hold(fakebin, 60)
    proc = start(["--config", str(cfg), "rerank", "--json"])
    pid = 0
    try:
        (pid,) = fakebin.wait_ready("claude-session")
        left = tmp_entries()
        assert len(left) == 2 and left[1] == left[0] + ".lock"  # the run is in progress
        proc.kill()  # no handler runs: the crash case
        finish(proc)
    finally:
        finish(proc)
        if pid and not gone(pid):
            os.kill(pid, signal.SIGKILL)  # the orphaned exec of this test, by its recorded pid
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
    assert tmp_entries() == left  # still there after the crash
    hold(fakebin, 0)
    # the dead holder's lease is taken over once expired and past its grace: age the row
    sql("UPDATE leases SET expires_at = '2020-01-01T00:00:00Z'")
    code, body = rerank(capsys, cfg)
    assert code == 0, body
    assert tmp_entries() == []  # the sweep after the new lease removed the dead run's leftovers
    assert zeta(body)["outcome"] == "ok"
    assert rows("SELECT count(*) FROM leases") == [(0,)]
